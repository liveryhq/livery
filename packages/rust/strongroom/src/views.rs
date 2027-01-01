//! Parallel staged zero-copy materialiser, [`View`] handle, logical-UTF-8-sorted lockstep
//! `TreeRef`/`ProllyNodeRef` base-tree cursor, directory-scoped [`WalkFilter`] with
//! untracked quarantine, racy-clean [`StatCache`] with unconditional alias carry-forward,
//! incremental `View::update`, conflict resolution, and annotation verification
//! (`spec/materialiser.md`).

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use livery_cbor::Reader;
use livery_os::{
    AtomicDir, AtomicFile, CloneMode, Durability, MadeRung, clone_file, open_readonly_shared,
    read_bytes_retry, remove_sealed_all, seal_readonly,
};
use sha2::{Digest as _, Sha256};

use crate::batch::{BatchBlockStore, WriteBatch};
use crate::diff::{
    diff_trees_scoped, is_dir_kind, is_sparse_ancestor, matches_sparse_target,
    normalize_sparse_paths,
};
use crate::digest::{DIGEST_SIZE, Digest, compute_digest_bytes, digest_stream, hex_encode};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::{Profile, escape_name, escape_siblings, unescape_name, validate_name};
use crate::merge::DirKind;
use crate::objects::ObjectEngine;
use crate::prolly::{
    DEFAULT_BOUNDARY_MASK, ProllyNodeRef, next_validated_prolly_child, next_validated_prolly_leaf,
};
use crate::prolly_map::{
    BlockStore, ReadOnlyBlockStore, is_flat_tree_bytes, iter_directory, write_directory,
};
use crate::recipe::{Recipe, RecipeSegment};
use crate::records::{StatCache, StatCacheEntry, ViewConflict, ViewMarker, ViewRecord};
use crate::store::Store;
use crate::tree::{
    ConflictTerm, EntryKind, EntryRef, TreeEntry, TreeRef, next_validated_tree_entry,
};

/// Marker filename written at the root of every materialised view.
pub const VIEW_MARKER_NAME: &str = ".strongroom-view";
/// Legacy Windows `MAX_PATH` threshold (`260`) reported in [`ViewStats::over_limit`].
pub const WINDOWS_MAX_PATH: usize = 260;

const COMPARE_CHUNK_BYTES: usize = 65_536;

#[inline]
fn map_io<T>(res: io::Result<T>, op: &'static str, path: &Path) -> Result<T> {
    match res {
        Ok(v) => Ok(v),
        Err(err) => Err(StoreError::io(op, path, err)),
    }
}

#[inline]
fn is_real_dir(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok_and(|m| m.file_type().is_dir())
}

pub(crate) fn path_to_utf8<'a>(path: &'a Path, child: &Path) -> Result<&'a str> {
    match path.to_str() {
        Some(s) => Ok(s),
        None => Err(StoreError::format(
            FormatErrorKind::InvalidUtf8,
            format!("path {} is not UTF-8", child.display()),
        )),
    }
}

fn ensure_parent_dir(dst: &Path) -> Result<()> {
    let parent = dst.parent().expect("view entry path has parent directory");
    map_io(fs::create_dir_all(parent), "create_dir_all", parent)
}

/// Ensure every intermediate directory between `view_root` and `dst.parent()` is a real
/// non-symlink directory contained inside `view_root`.
///
/// When `force_replace_non_dirs` is `false`, any intermediate symlink or non-directory node
/// fails closed with [`FormatErrorKind::SymlinkEscape`]. When `true`, non-directory
/// intermediate nodes are unlinked (without following symlinks) and replaced with real
/// directories.
pub(crate) fn ensure_safe_parent_dir(
    view_root: &Path,
    dst: &Path,
    force_replace_non_dirs: bool,
) -> Result<()> {
    let parent = dst.parent().ok_or_else(|| {
        StoreError::format(
            FormatErrorKind::SymlinkEscape,
            format!("destination {} has no parent directory", dst.display()),
        )
    })?;
    let rel_parent = parent.strip_prefix(view_root).map_err(|_| {
        StoreError::format(
            FormatErrorKind::SymlinkEscape,
            format!(
                "destination {} escapes view root {}",
                dst.display(),
                view_root.display()
            ),
        )
    })?;
    let mut cur = view_root.to_path_buf();
    for comp in rel_parent.components() {
        match comp {
            Component::Normal(seg) => {
                cur.push(seg);
                match fs::symlink_metadata(&cur) {
                    Ok(meta) if meta.file_type().is_dir() => {}
                    Ok(_) => {
                        if force_replace_non_dirs {
                            remove_dest(&cur)?;
                            map_io(fs::create_dir(&cur), "create_dir", &cur)?;
                        } else {
                            return Err(StoreError::format(
                                FormatErrorKind::SymlinkEscape,
                                format!(
                                    "intermediate component {} in view {} is not a real directory",
                                    cur.display(),
                                    view_root.display()
                                ),
                            ));
                        }
                    }
                    Err(err) if err.kind() == io::ErrorKind::NotFound => {
                        map_io(fs::create_dir(&cur), "create_dir", &cur)?;
                    }
                    Err(err) => return Err(StoreError::io("lstat", &cur, err)),
                }
            }
            _ => {
                return Err(StoreError::format(
                    FormatErrorKind::SymlinkEscape,
                    format!(
                        "destination {} contains non-normal parent component",
                        dst.display()
                    ),
                ));
            }
        }
    }
    Ok(())
}

/// Resolve `at` to a canonical absolute [`PathBuf`] without following a final leaf symlink,
/// so `ViewRecord.at` and `StatCache` remain stable across `chdir` and `/var` symlinks.
pub(crate) fn canonicalize_view_target_path(at: &Path) -> Result<PathBuf> {
    let abs = if at.is_absolute() {
        normalize_lexical(at)
    } else {
        let cwd = map_io(std::env::current_dir(), "current_dir", at)?;
        normalize_lexical(&cwd.join(at))
    };
    if let Ok(meta) = fs::symlink_metadata(&abs)
        && meta.file_type().is_dir()
        && let Ok(canon) = fs::canonicalize(&abs)
    {
        return Ok(canon);
    }
    let mut existing = abs.clone();
    let mut tail_parts = Vec::new();
    while !fs::symlink_metadata(&existing).is_ok_and(|m| m.file_type().is_dir())
        && let Some(name) = existing.file_name()
    {
        tail_parts.push(name.to_os_string());
        existing.pop();
    }
    let mut resolved = fs::canonicalize(&existing).unwrap_or(existing);
    for part in tail_parts.into_iter().rev() {
        resolved.push(part);
    }
    Ok(resolved)
}

fn is_materialisable_leaf_kind(kind: EntryKind) -> bool {
    kind.is_file() || matches!(kind, EntryKind::Symlink | EntryKind::Conflict)
}

fn current_epoch_ns() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| u64::try_from(d.as_nanos()).unwrap_or(u64::MAX))
        .unwrap_or(0)
}

#[inline]
fn join_rel(prefix: &str, name: &str) -> String {
    if prefix.is_empty() {
        name.to_owned()
    } else {
        format!("{prefix}/{name}")
    }
}

/// Select the [`livery_os::CloneMode`] for materialising a loose store object.
#[inline]
pub(crate) const fn select_loose_clone_mode(writable: bool, executable: bool) -> CloneMode {
    if writable {
        CloneMode::Writable
    } else if executable {
        CloneMode::ReadOnlyExecutable
    } else {
        CloneMode::ReadOnly
    }
}

/// Filesystem entry classification passed to [`WalkFilter::classify`] from the directory
/// walk's `symlink_metadata` call.
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
pub enum DiskEntryKind {
    /// Regular non-executable file.
    File,
    /// Regular executable file (`mode & 0o100 != 0` on Unix).
    Executable,
    /// Symbolic link.
    Symlink,
    /// Directory.
    Directory,
    /// Special node (FIFO, socket, block/character device).
    Other,
}

/// Classification returned by [`WalkFilter::classify`] for untracked paths and directories.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum FilterDecision {
    /// Include the entry in `status()` and `collect()`.
    Include,
    /// Ignore the entry (pruning untracked directories before `readdir()`, or descending
    /// in tracked-only mode when the directory exists in the base tree).
    Ignore,
    /// Quarantine an untracked entry: skip reading, hashing, or ingesting it, leave it
    /// untouched on disk, and surface a [`QuarantinedPath`] diagnostic.
    Quarantine {
        /// Human-readable explanation of why the path was quarantined.
        reason: String,
    },
}

/// Diagnostic record for an untracked path skipped due to [`FilterDecision::Quarantine`].
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct QuarantinedPath {
    /// Logical relative POSIX path within the view or collected directory.
    pub path: String,
    /// Quarantine reason reported by [`WalkFilter::classify`].
    pub reason: String,
}

/// Directory-scoped filter consulted during [`View::status`] and [`WriteBatch::collect`].
///
/// Tracked non-directory entries in the view's base tree always win over filter rules and
/// never invoke [`WalkFilter::classify`].
pub trait WalkFilter {
    /// Push lexical directory state when entering `rel_dir` (`""` at the walk root).
    fn enter_dir(&mut self, rel_dir: &str, dir_path: &Path) -> Result<()> {
        let _ = (rel_dir, dir_path);
        Ok(())
    }

    /// Pop lexical directory state when leaving the most recently entered directory.
    fn leave_dir(&mut self) {}

    /// Classify an entry at `rel_path` with single-segment logical `name`, filesystem
    /// `kind`, and `size` (in bytes, `0` for non-files).
    fn classify(
        &self,
        rel_path: &str,
        name: &str,
        kind: DiskEntryKind,
        size: u64,
    ) -> FilterDecision;
}

/// Built-in [`WalkFilter`] matching `fnmatch`-style ignore globs, optional quarantine
/// globs, and an optional maximum untracked file byte cap.
#[derive(Clone, Debug, Default)]
pub struct GlobWalkFilter {
    ignore_globs: Vec<String>,
    quarantine_globs: Vec<(String, String)>,
    max_blob_bytes: Option<(u64, String)>,
}

impl GlobWalkFilter {
    /// Construct a [`GlobWalkFilter`] ignoring paths or basenames matching `ignore_globs`.
    pub fn new<I, S>(ignore_globs: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        Self {
            ignore_globs: ignore_globs.into_iter().map(Into::into).collect(),
            quarantine_globs: Vec::new(),
            max_blob_bytes: None,
        }
    }

    /// Add a glob pattern that quarantines matching untracked entries with `reason`.
    pub fn with_quarantine_glob(
        mut self,
        pattern: impl Into<String>,
        reason: impl Into<String>,
    ) -> Self {
        self.quarantine_globs.push((pattern.into(), reason.into()));
        self
    }

    /// Quarantine untracked regular files whose size exceeds `max_bytes`.
    pub fn with_max_blob_bytes(mut self, max_bytes: u64, reason: impl Into<String>) -> Self {
        self.max_blob_bytes = Some((max_bytes, reason.into()));
        self
    }
}

impl WalkFilter for GlobWalkFilter {
    fn classify(
        &self,
        rel_path: &str,
        name: &str,
        kind: DiskEntryKind,
        size: u64,
    ) -> FilterDecision {
        for pat in &self.ignore_globs {
            if fnmatch_case(rel_path, pat)
                || fnmatch_case(name, pat)
                || rel_path.split('/').any(|seg| fnmatch_case(seg, pat))
            {
                return FilterDecision::Ignore;
            }
        }
        for (pat, reason) in &self.quarantine_globs {
            if fnmatch_case(rel_path, pat) || fnmatch_case(name, pat) {
                return FilterDecision::Quarantine {
                    reason: reason.clone(),
                };
            }
        }
        if matches!(kind, DiskEntryKind::File | DiskEntryKind::Executable)
            && let Some((cap, ref reason)) = self.max_blob_bytes
            && size > cap
        {
            return FilterDecision::Quarantine {
                reason: reason.clone(),
            };
        }
        FilterDecision::Include
    }
}

/// Per-rung placement statistics returned by [`Store::view`] and [`View::update`].
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ViewStats {
    /// Total materialised or updated entries.
    pub entries: usize,
    /// Number of loose files materialised via copy-on-write cloning.
    pub cloned: usize,
    /// Number of loose files materialised via hardlinking.
    pub hardlinked: usize,
    /// Number of files materialised via byte copying or direct `.pack` decompression.
    pub copied: usize,
    /// Number of symbolic links created.
    pub symlinks: usize,
    /// Number of conflict entries materialised.
    pub conflicts: usize,
    /// Number of special entries (`Fifo`, `Socket`, `BlockDev`, `CharDev`, `Version`)
    /// recorded without on-disk nodes.
    pub parked: usize,
    /// Mapping from logical relative path to `%XX`-escaped on-disk relative path.
    pub escaped: BTreeMap<String, String>,
    /// Relative on-disk paths whose full destination exceeded [`WINDOWS_MAX_PATH`] (`260`).
    pub over_limit: Vec<String>,
}

impl ViewStats {
    pub(crate) fn record_rung(&mut self, rung: MadeRung) {
        match rung {
            MadeRung::Clone => self.cloned += 1,
            MadeRung::Hardlink => self.hardlinked += 1,
            MadeRung::Copy => self.copied += 1,
        }
    }
}

/// Read-only working-tree comparison returned by [`View::status`].
#[derive(Clone, Debug, Default, PartialEq, Eq, Hash)]
pub struct ViewStatus {
    /// Sorted logical paths added on disk outside the base tree.
    pub added: Vec<String>,
    /// Sorted logical paths whose on-disk contents, kind, or executable bit changed.
    pub modified: Vec<String>,
    /// Sorted logical paths missing on disk compared to the base tree.
    pub removed: Vec<String>,
    /// Sorted logical paths still carrying unresolved conflict markers.
    pub conflicts: Vec<String>,
    /// Sorted untracked paths skipped due to [`FilterDecision::Quarantine`].
    pub quarantined: Vec<QuarantinedPath>,
}

impl ViewStatus {
    /// Return `true` when `added`, `modified`, `removed`, `conflicts`, and `quarantined`
    /// are all empty.
    #[inline]
    pub fn is_clean(&self) -> bool {
        self.added.is_empty()
            && self.modified.is_empty()
            && self.removed.is_empty()
            && self.conflicts.is_empty()
            && self.quarantined.is_empty()
    }
}

/// Snapshot outcome returned by [`WriteBatch::collect`].
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct CollectedTree {
    /// Staged root directory [`Digest`].
    pub digest: Digest,
    /// Root directory representation (`DirKind::Flat` or `DirKind::Large`).
    pub kind: DirKind,
    /// Sorted untracked paths skipped due to [`FilterDecision::Quarantine`].
    pub quarantined: Vec<QuarantinedPath>,
}

/// Resolution strategy passed to [`View::resolve_conflict`].
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
pub enum ConflictChoice {
    /// Accept whatever file state the user edited in the working tree.
    #[default]
    Working,
    /// Restore `removes[0]` (`base`).
    Base,
    /// Remove the conflicted path and prune empty parent directories.
    Delete,
    /// Materialise `adds[index]` (`0`-based side index).
    Side(usize),
}

/// `%XX` filename unescaping policy for [`CollectOptions`].
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
pub enum UnescapeMode {
    /// Unescape automatically when `.strongroom-view` is present.
    #[default]
    Auto,
    /// Always unescape `%XX` sequences under [`Profile::Portable`].
    Always,
    /// Treat on-disk filenames literally without `%XX` decoding.
    Never,
}

/// Options governing [`Store::view`].
#[derive(Clone, Debug)]
#[non_exhaustive]
pub struct ViewOptions {
    /// Materialise files and directories as writable (`true` by default; `false` seals
    /// files and POSIX directories read-only).
    pub writable: bool,
    /// Filename portability profile override (`None` inherits `store.manifest().profile()`).
    pub profile: Option<Profile>,
    /// Maximum worker threads used during staged blob placement (`4` by default).
    pub max_workers: usize,
    /// Optional sparse checkout relative path prefixes.
    pub paths: Option<Vec<String>>,
    /// Materialise `.conflict-<N>` sidecar files for binary/kind conflicts.
    pub materialize_sides: bool,
    /// Optional caller-supplied view identifier (`None` generates a random 32-hex ID).
    pub id: Option<String>,
}

impl Default for ViewOptions {
    fn default() -> Self {
        Self {
            writable: true,
            profile: None,
            max_workers: 4,
            paths: None,
            materialize_sides: false,
            id: None,
        }
    }
}

impl ViewOptions {
    /// Construct default writable [`ViewOptions`].
    pub fn new() -> Self {
        Self::default()
    }

    /// Construct read-only [`ViewOptions`] (`writable = false`).
    pub fn read_only() -> Self {
        Self {
            writable: false,
            ..Self::default()
        }
    }
}

/// Options governing [`View::status`].
#[derive(Default)]
#[non_exhaustive]
pub struct StatusOptions<'a> {
    /// Optional directory-scoped [`WalkFilter`] for untracked entries and directory pruning.
    pub filter: Option<&'a mut dyn WalkFilter>,
    /// Optional filename profile override (`None` inherits `store.manifest().profile()`).
    pub profile: Option<Profile>,
}

impl fmt::Debug for StatusOptions<'_> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("StatusOptions")
            .field("has_filter", &self.filter.is_some())
            .field("profile", &self.profile)
            .finish()
    }
}

impl<'a> StatusOptions<'a> {
    /// Construct default [`StatusOptions`].
    pub fn new() -> Self {
        Self::default()
    }

    /// Attach a [`WalkFilter`] to these options.
    pub fn with_filter(filter: &'a mut dyn WalkFilter) -> Self {
        Self {
            filter: Some(filter),
            profile: None,
        }
    }
}

/// Options governing [`WriteBatch::collect`].
#[non_exhaustive]
pub struct CollectOptions<'a> {
    /// Optional directory-scoped [`WalkFilter`] for untracked entries, directory pruning,
    /// and untracked quarantine.
    pub filter: Option<&'a mut dyn WalkFilter>,
    /// Optional subset of top-level directory entry names to collect.
    pub names: Option<Vec<String>>,
    /// Relative POSIX paths to mark executable regardless of host filesystem mode bits.
    pub executable: Vec<String>,
    /// Optional filename profile override (`None` inherits `store.manifest().profile()`).
    pub profile: Option<Profile>,
    /// Consult and update `index/stat/<sha256(resolved_at)>.cbor` (`true` by default).
    pub use_stat_cache: bool,
    /// `%XX` filename unescaping policy (`UnescapeMode::Auto` by default).
    pub unescape: UnescapeMode,
    /// Optional FastCDC `SRR1` chunking threshold override (`None` inherits
    /// `store.policy().chunk_threshold()`).
    pub chunk_threshold: Option<u64>,
    /// When `true`, round-trip unedited conflict markers back into [`EntryKind::Conflict`]
    /// entries instead of failing with [`FormatErrorKind::UnresolvedConflict`].
    pub allow_conflicts: bool,
}

impl fmt::Debug for CollectOptions<'_> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("CollectOptions")
            .field("has_filter", &self.filter.is_some())
            .field("names", &self.names)
            .field("executable", &self.executable)
            .field("profile", &self.profile)
            .field("use_stat_cache", &self.use_stat_cache)
            .field("unescape", &self.unescape)
            .field("chunk_threshold", &self.chunk_threshold)
            .field("allow_conflicts", &self.allow_conflicts)
            .finish()
    }
}

impl Default for CollectOptions<'_> {
    fn default() -> Self {
        Self {
            filter: None,
            names: None,
            executable: Vec::new(),
            profile: None,
            use_stat_cache: true,
            unescape: UnescapeMode::Auto,
            chunk_threshold: None,
            allow_conflicts: false,
        }
    }
}

impl<'a> CollectOptions<'a> {
    /// Construct default [`CollectOptions`].
    pub fn new() -> Self {
        Self::default()
    }

    /// Attach a [`WalkFilter`] to these options.
    pub fn with_filter(filter: &'a mut dyn WalkFilter) -> Self {
        Self {
            filter: Some(filter),
            ..Self::default()
        }
    }
}

/// Handle to one materialised checkout directory managed by a [`Store`].
///
/// Dropping a `View` releases only the in-memory handle without modifying files on disk;
/// call [`View::remove`] to verify `.strongroom-view`, unseal, and delete the checkout.
#[derive(Clone, Debug)]
pub struct View<'a> {
    store: &'a Store,
    record: ViewRecord,
    profile: Profile,
    materialize_sides: bool,
}

impl<'a> View<'a> {
    pub(crate) const fn new(
        store: &'a Store,
        record: ViewRecord,
        profile: Profile,
        materialize_sides: bool,
    ) -> Self {
        Self {
            store,
            record,
            profile,
            materialize_sides,
        }
    }

    /// Return the unique view identifier stored in `.strongroom-view`.
    #[inline]
    pub fn id(&self) -> &str {
        self.record.id()
    }

    /// Return the checkout directory [`Path`].
    #[inline]
    pub fn path(&self) -> &Path {
        Path::new(self.record.at())
    }

    /// Return the recorded root directory [`Digest`].
    #[inline]
    pub const fn tree(&self) -> Digest {
        self.record.tree()
    }

    /// Return whether this view was materialised as writable.
    #[inline]
    pub const fn writable(&self) -> bool {
        self.record.writable()
    }

    /// Borrow normalized sparse checkout prefixes (empty for a full view).
    #[inline]
    pub fn paths(&self) -> &[String] {
        self.record.paths()
    }

    /// Borrow recorded unresolved conflicts keyed by logical relative path.
    #[inline]
    pub const fn conflicts(&self) -> &BTreeMap<String, ViewConflict> {
        self.record.conflicts()
    }

    /// Borrow the underlying store-side [`ViewRecord`].
    #[inline]
    pub const fn record(&self) -> &ViewRecord {
        &self.record
    }

    /// Compare this checkout on disk against its base tree without mutating the store.
    pub fn status(&self, opts: &mut StatusOptions<'_>) -> Result<ViewStatus> {
        let prof = opts.profile.unwrap_or(self.profile);
        let filter: Option<&mut dyn WalkFilter> = match opts.filter {
            Some(ref mut f) => Some(&mut **f),
            None => None,
        };
        status_at(self.store.engine(), self.path(), prof, filter)
    }

    /// Incrementally switch this view to `tree` (and optional sparse `paths`), refusing
    /// dirty deltas with [`FormatErrorKind::DirtyView`] unless `force` is `true`.
    pub fn update(
        &mut self,
        tree: Digest,
        paths: Option<&[String]>,
        force: bool,
    ) -> Result<ViewStats> {
        if tree.algorithm() != self.store.algorithm() {
            return Err(StoreError::format(
                FormatErrorKind::UnknownAlgorithm,
                format!(
                    "target tree algorithm {} != store algorithm {}",
                    tree.algorithm(),
                    self.store.algorithm()
                ),
            ));
        }
        let at_path = self.path().to_path_buf();
        let (updated_marker, stats) = update_view_at(
            self.store.engine(),
            &at_path,
            tree.as_bytes(),
            paths,
            force,
            self.profile,
            self.materialize_sides,
        )?;
        let new_rec = ViewRecord::new(
            updated_marker.view_id(),
            self.record.at(),
            tree,
            updated_marker.writable(),
            updated_marker.paths().to_vec(),
            updated_marker.conflicts().clone(),
        )?;
        self.store.save_view_record(&new_rec)?;
        self.record = new_rec;
        Ok(stats)
    }

    /// Resolve one conflicted `rel_path` in this view using `choice` and persist the
    /// updated `.strongroom-view` marker and `index/views/<id>.cbor` record.
    pub fn resolve_conflict(&mut self, rel_path: &str, choice: ConflictChoice) -> Result<()> {
        let at_path = self.path().to_path_buf();
        let updated_marker = resolve_conflict_at(
            self.store.engine(),
            &at_path,
            rel_path,
            choice,
            false,
            self.profile,
        )?;
        let new_rec = ViewRecord::new(
            updated_marker.view_id(),
            self.record.at(),
            self.record.tree(),
            updated_marker.writable(),
            updated_marker.paths().to_vec(),
            updated_marker.conflicts().clone(),
        )?;
        self.store.save_view_record(&new_rec)?;
        self.record = new_rec;
        Ok(())
    }

    /// Materialise `.conflict-<N>` sidecar files on demand for conflicted `rel_path`
    /// without clearing the conflict marker.
    pub fn materialize_conflict_sides(&self, rel_path: &str) -> Result<()> {
        let _ = resolve_conflict_at(
            self.store.engine(),
            self.path(),
            rel_path,
            ConflictChoice::Working,
            true,
            self.profile,
        )?;
        Ok(())
    }

    /// Verify `.strongroom-view` matches `self.id()`, unseal and delete the checkout
    /// directory via [`livery_os::remove_sealed_all`], and delete `index/views/<id>.cbor`.
    pub fn remove(self) -> Result<()> {
        let at_path = self.path();
        match fs::symlink_metadata(at_path) {
            Ok(_) => remove_view_dir(at_path, self.id())?,
            Err(err) if err.kind() == io::ErrorKind::NotFound => {}
            Err(err) => return Err(StoreError::io("stat_view", at_path, err)),
        }
        self.store
            .engine()
            .tier()
            .remove(&format!("index/views/{}.cbor", self.id()), None)?;
        Ok(())
    }
}

/// Case-sensitive `fnmatch` glob matcher supporting `*`, `?`, `[abc]`, `[!abc]`, and
/// `[a-z]` character classes.
pub(crate) fn fnmatch_case(text: &str, pattern: &str) -> bool {
    let t: Vec<char> = text.chars().collect();
    let p: Vec<char> = pattern.chars().collect();
    let mut ti = 0usize;
    let mut pi = 0usize;
    let mut star_pi: Option<usize> = None;
    let mut star_ti = 0usize;

    while ti < t.len() {
        if pi < p.len() && p[pi] == '?' {
            ti += 1;
            pi += 1;
        } else if pi < p.len() && p[pi] == '*' {
            star_pi = Some(pi);
            star_ti = ti;
            pi += 1;
        } else if pi < p.len()
            && p[pi] == '['
            && let Some((matched, next_pi)) = match_char_class(&p, pi + 1, t[ti])
        {
            if matched {
                ti += 1;
                pi = next_pi;
            } else if let Some(sp) = star_pi {
                pi = sp + 1;
                star_ti += 1;
                ti = star_ti;
            } else {
                return false;
            }
        } else if pi < p.len() && p[pi] == t[ti] {
            ti += 1;
            pi += 1;
        } else if let Some(sp) = star_pi {
            pi = sp + 1;
            star_ti += 1;
            ti = star_ti;
        } else {
            return false;
        }
    }
    while pi < p.len() && p[pi] == '*' {
        pi += 1;
    }
    pi == p.len()
}

fn match_char_class(pat: &[char], mut idx: usize, ch: char) -> Option<(bool, usize)> {
    if idx >= pat.len() {
        return None;
    }
    let negate = pat[idx] == '!' || pat[idx] == '^';
    if negate {
        idx += 1;
    }
    let start_items = idx;
    let mut matched = false;
    while idx < pat.len() {
        if pat[idx] == ']' && idx > start_items {
            return Some((if negate { !matched } else { matched }, idx + 1));
        }
        let lo = pat[idx];
        if idx + 2 < pat.len() && pat[idx + 1] == '-' && pat[idx + 2] != ']' {
            let hi = pat[idx + 2];
            if lo <= ch && ch <= hi {
                matched = true;
            }
            idx += 3;
        } else {
            if lo == ch {
                matched = true;
            }
            idx += 1;
        }
    }
    None
}

#[cfg(unix)]
fn file_is_executable(meta: &fs::Metadata) -> bool {
    use std::os::unix::fs::PermissionsExt;
    (meta.permissions().mode() & 0o100) != 0
}

#[cfg(not(unix))]
fn file_is_executable(_meta: &fs::Metadata) -> bool {
    false
}

#[cfg(unix)]
fn chmod_view_file(dst: &Path, executable: bool, writable: bool) -> Result<()> {
    use std::os::unix::fs::PermissionsExt;
    let mode = match (executable, writable) {
        (true, true) => 0o755,
        (true, false) => 0o555,
        (false, true) => 0o644,
        (false, false) => 0o444,
    };
    map_io(
        fs::set_permissions(dst, fs::Permissions::from_mode(mode)),
        "chmod",
        dst,
    )
}

#[cfg(not(unix))]
fn chmod_view_file(dst: &Path, _executable: bool, writable: bool) -> Result<()> {
    let mut perms = map_io(fs::metadata(dst), "stat_chmod", dst)?.permissions();
    perms.set_readonly(!writable);
    map_io(fs::set_permissions(dst, perms), "chmod", dst)
}

#[cfg(unix)]
pub(crate) fn create_symlink(_view_root: &Path, target: &str, dst: &Path) -> Result<()> {
    map_io(std::os::unix::fs::symlink(target, dst), "symlink", dst)
}

#[cfg(windows)]
pub(crate) fn create_symlink(_view_root: &Path, target: &str, dst: &Path) -> Result<()> {
    let resolved = dst.parent().unwrap_or(Path::new(".")).join(target);
    let res = if resolved.is_dir() {
        std::os::windows::fs::symlink_dir(target, dst)
    } else {
        std::os::windows::fs::symlink_file(target, dst)
    };
    map_io(res, "symlink", dst)
}

fn make_stat_entry(
    meta: &fs::Metadata,
    digest: [u8; DIGEST_SIZE],
    executable: bool,
    chunked: bool,
) -> StatCacheEntry {
    let mtime_ns = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos() as i128)
        .unwrap_or(0);
    #[cfg(unix)]
    let (ctime_ns, ino) = {
        use std::os::unix::fs::MetadataExt;
        let c = i128::from(meta.ctime()) * 1_000_000_000 + i128::from(meta.ctime_nsec());
        (c, meta.ino())
    };
    #[cfg(not(unix))]
    let (ctime_ns, ino) = (0i128, 0u64);

    StatCacheEntry {
        size: meta.len(),
        mtime_ns,
        ctime_ns,
        ino,
        digest,
        executable,
        chunked,
    }
}

fn stat_entry_matches(
    meta: &fs::Metadata,
    cached: &StatCacheEntry,
    executable: bool,
    synced_at_ns: u64,
) -> bool {
    let mtime_ns = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos() as i128)
        .unwrap_or(0);
    meta.len() == cached.size
        && executable == cached.executable
        && mtime_ns == cached.mtime_ns
        && mtime_ns < i128::from(synced_at_ns)
        && inode_entry_matches(meta, cached)
}

#[cfg(unix)]
fn inode_entry_matches(meta: &fs::Metadata, cached: &StatCacheEntry) -> bool {
    use std::os::unix::fs::MetadataExt;
    let ctime_ns = i128::from(meta.ctime()) * 1_000_000_000 + i128::from(meta.ctime_nsec());
    cached.ino == 0 || (ctime_ns == cached.ctime_ns && meta.ino() == cached.ino)
}

/// The standard library exposes no inode or change time here, so size and mtime decide.
#[cfg(not(unix))]
fn inode_entry_matches(_meta: &fs::Metadata, _cached: &StatCacheEntry) -> bool {
    true
}

pub(crate) fn normalize_lexical(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for comp in path.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    out
}

fn check_symlink_contained(view_root: &Path, link_path: &Path, target: &str) -> Result<()> {
    let root_real = map_io(fs::canonicalize(view_root), "canonicalize_root", view_root)?;
    let link_parent = link_path
        .parent()
        .expect("symlink path has parent directory");
    let parent_real = map_io(
        fs::canonicalize(link_parent),
        "canonicalize_parent",
        link_parent,
    )?;
    let candidate = parent_real.join(target);

    let mut cur = normalize_lexical(&candidate);
    let mut seen_links = BTreeSet::new();
    while fs::symlink_metadata(&cur)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
    {
        if !seen_links.insert(cur.clone()) {
            return Err(StoreError::format(
                FormatErrorKind::SymlinkEscape,
                format!(
                    "symlink {:?} -> {target:?} forms a symlink loop",
                    link_path.file_name()
                ),
            ));
        }
        let next_target = map_io(fs::read_link(&cur), "read_link", &cur)?;
        let base = cur.parent().expect("symlink path has parent directory");
        cur = normalize_lexical(&base.join(next_target));
    }

    let mut existing = cur.clone();
    let mut tail_parts = Vec::new();
    while !existing.exists() {
        let name = existing
            .file_name()
            .expect("non-root component while walking to existing ancestor")
            .to_os_string();
        tail_parts.push(name);
        assert!(existing.pop());
    }
    let mut resolved = fs::canonicalize(&existing).unwrap_or_else(|_| normalize_lexical(&existing));
    for part in tail_parts.into_iter().rev() {
        resolved.push(part);
    }
    let resolved_norm = normalize_lexical(&resolved);
    if !resolved_norm.starts_with(&root_real) {
        return Err(StoreError::format(
            FormatErrorKind::SymlinkEscape,
            format!(
                "symlink {:?} -> {target:?} escapes view root",
                link_path.file_name()
            ),
        ));
    }
    Ok(())
}

/// Return a local read-only file path for `digest`, returning the direct loose object path
/// when `digest` resides in `objects/<algorithm>/` or extracting packed objects into
/// `index/extracted/<hex>` (`0o444`, zero `.x` suffix on any OS).
pub(crate) fn object_path_or_extract(
    engine: &ObjectEngine,
    digest: &[u8; DIGEST_SIZE],
) -> Result<PathBuf> {
    if let Some(loose) = engine.backing_file(digest)? {
        return Ok(loose);
    }
    engine.extract_to_cache(digest)
}

fn write_recipe_to_file(
    engine: &Arc<ObjectEngine>,
    recipe: &Recipe,
    dst: &Path,
    out: &mut dyn Write,
) -> Result<()> {
    for seg in recipe.segments() {
        match seg {
            RecipeSegment::Hole { size } => {
                let zeros = [0u8; 16_384];
                let mut rem = *size;
                while rem > 0 {
                    let step = usize::try_from(rem.min(zeros.len() as u64)).unwrap_or(0);
                    map_io(out.write_all(&zeros[..step]), "write_recipe_hole", dst)?;
                    rem -= step as u64;
                }
            }
            RecipeSegment::Literal { data } => {
                map_io(out.write_all(data), "write_recipe_literal", dst)?;
            }
            RecipeSegment::Chunk { digest, .. } => {
                let chunk = engine.get(digest, None)?;
                map_io(out.write_all(&chunk), "write_recipe_chunk", dst)?;
            }
            RecipeSegment::Slice {
                digest,
                offset,
                size,
            } => {
                let len = usize::try_from(*size).expect("recipe slice fits in usize");
                let mut buf = vec![0u8; len];
                let reader = engine.open_object(digest)?;
                let got = reader.read_at(*offset, &mut buf)?;
                if got != len {
                    return Err(StoreError::Integrity {
                        message: format!("short recipe slice read for {}", hex_encode(digest)),
                    });
                }
                map_io(out.write_all(&buf), "write_recipe_slice", dst)?;
            }
            RecipeSegment::Span { digest, .. } => {
                let sub_raw = engine.get(digest, None)?;
                let sub = Recipe::decode(&sub_raw)?;
                write_recipe_to_file(engine, &sub, dst, out)?;
            }
        }
    }
    Ok(())
}

/// Materialise a single raw blob (`is_chunked == false`) or explicit `SRR1` chunked recipe
/// (`is_chunked == true`) at `dst` without routing packed objects through
/// `index/extracted/`.
pub(crate) fn materialize_blob(
    engine: &Arc<ObjectEngine>,
    digest: &[u8; DIGEST_SIZE],
    dst: &Path,
    executable: bool,
    is_chunked: bool,
    writable: bool,
    direct_in_stage: bool,
) -> Result<MadeRung> {
    ensure_parent_dir(dst)?;

    if is_chunked {
        let raw = engine.get(digest, None)?;
        let recipe = Recipe::decode(&raw)?;
        if direct_in_stage {
            let mut file = map_io(
                OpenOptions::new()
                    .write(true)
                    .create(true)
                    .truncate(true)
                    .open(dst),
                "create_dest",
                dst,
            )?;
            write_recipe_to_file(engine, &recipe, dst, &mut file)?;
        } else {
            let mut staged = AtomicFile::new(dst, Durability::Os)?;
            write_recipe_to_file(engine, &recipe, dst, &mut staged)?;
            staged.commit()?;
        }
        chmod_view_file(dst, executable, writable)?;
        return Ok(MadeRung::Copy);
    }

    if let Some(loose_src) = engine.backing_file(digest)? {
        let mode = select_loose_clone_mode(writable, executable);
        let rung = clone_file(&loose_src, dst, mode)?;
        if writable && executable {
            chmod_view_file(dst, true, true)?;
        }
        return Ok(rung);
    }

    let plain = engine.get(digest, None)?;
    if direct_in_stage {
        map_io(fs::write(dst, &plain), "write_dest", dst)?;
    } else {
        let mut staged = AtomicFile::new(dst, Durability::Os)?;
        let sp = staged.staging_path().to_path_buf();
        map_io(staged.write_all(&plain), "write_staging", &sp)?;
        staged.commit()?;
    }
    chmod_view_file(dst, executable, writable)?;
    Ok(MadeRung::Copy)
}

fn seal_dirs_readonly_recursive(root: &Path) -> Result<()> {
    let mut dirs = Vec::new();
    let mut stack = vec![root.to_path_buf()];
    while let Some(cur) = stack.pop() {
        dirs.push(cur.clone());
        let rd = map_io(fs::read_dir(&cur), "read_dir", &cur)?;
        for entry_res in rd {
            let entry = map_io(entry_res, "read_dir_entry", &cur)?;
            let p = entry.path();
            let meta = map_io(fs::symlink_metadata(&p), "lstat", &p)?;
            if meta.is_dir() {
                stack.push(p);
            }
        }
    }
    for dir in dirs.iter().rev() {
        seal_readonly(dir)?;
    }
    Ok(())
}

fn unseal_dirs_writable_recursive(root: &Path) -> Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mut stack = vec![root.to_path_buf()];
        while let Some(cur) = stack.pop() {
            let meta = map_io(fs::symlink_metadata(&cur), "lstat", &cur)?;
            let mode = (meta.permissions().mode() & 0o7777) | 0o700;
            map_io(
                fs::set_permissions(&cur, fs::Permissions::from_mode(mode)),
                "chmod_unseal",
                &cur,
            )?;
            let rd = map_io(fs::read_dir(&cur), "read_dir", &cur)?;
            for entry_res in rd {
                let entry = map_io(entry_res, "read_dir_entry", &cur)?;
                let p = entry.path();
                let child_meta = map_io(fs::symlink_metadata(&p), "lstat", &p)?;
                if child_meta.is_dir() {
                    stack.push(p);
                }
            }
        }
    }
    #[cfg(not(unix))]
    {
        let _ = root;
    }
    Ok(())
}

fn remove_dest(dst: &Path) -> Result<()> {
    if fs::symlink_metadata(dst).is_ok() {
        remove_sealed_all(dst)?;
    }
    Ok(())
}

/// Remove `dir` if it is empty, and say whether it is gone.
///
/// Windows refuses for a moment while another program, such as a virus scanner, has the
/// directory open. An empty directory is therefore tried again there.
fn remove_empty_dir(dir: &Path) -> bool {
    for attempt in 0..8 {
        if fs::remove_dir(dir).is_ok() {
            return true;
        }
        let is_empty = || fs::read_dir(dir).is_ok_and(|mut entries| entries.next().is_none());
        if !cfg!(windows) || !is_empty() {
            return false;
        }
        thread::sleep(Duration::from_millis(1 << attempt));
    }
    false
}

fn prune_empty_dirs(root: &Path, start_dir: &Path) {
    let mut cur = start_dir.to_path_buf();
    while cur != root && cur.starts_with(root) {
        if !remove_empty_dir(&cur) {
            break;
        }
        assert!(cur.pop());
    }
}

fn decode_entry_name(child_name: &str, should_unescape: bool, profile: Profile) -> Result<String> {
    if should_unescape && profile == Profile::Portable {
        validate_name(child_name, Profile::Portable)?;
        unescape_name(child_name)
    } else {
        validate_name(child_name, profile)?;
        Ok(child_name.to_owned())
    }
}

fn find_disk_path_for_logical(at: &Path, rel_path: &str, profile: Profile) -> Option<PathBuf> {
    let mut cur = at.to_path_buf();
    for part in rel_path.split('/') {
        if !is_real_dir(&cur) {
            return None;
        }
        let direct = cur.join(part);
        if fs::symlink_metadata(&direct).is_ok() {
            cur = direct;
            continue;
        }
        let mut found = None;
        if profile == Profile::Portable
            && let Ok(rd) = fs::read_dir(&cur)
        {
            for entry in rd.flatten() {
                if let Some(name) = entry.file_name().to_str()
                    && let Ok(u) = unescape_name(name)
                    && u == part
                {
                    found = Some(entry.path());
                    break;
                }
            }
        }
        cur = found?;
    }
    Some(cur)
}

fn compute_disk_path_for_logical(at: &Path, rel_path: &str, profile: Profile) -> Result<PathBuf> {
    let mut cur = at.to_path_buf();
    for part in rel_path.split('/') {
        if is_real_dir(&cur) {
            let direct = cur.join(part);
            if fs::symlink_metadata(&direct).is_ok() {
                cur = direct;
                continue;
            }
            if profile == Profile::Portable
                && let Ok(rd) = fs::read_dir(&cur)
            {
                let mut matched = None;
                for entry in rd.flatten() {
                    if let Some(name) = entry.file_name().to_str()
                        && let Ok(u) = unescape_name(name)
                        && u == part
                    {
                        matched = Some(entry.path());
                        break;
                    }
                }
                if let Some(found) = matched {
                    cur = found;
                    continue;
                }
            }
        }
        let disk_part = if profile == Profile::Portable {
            escape_name(part, false)?
        } else {
            part.to_owned()
        };
        cur.push(disk_part);
    }
    Ok(cur)
}

fn is_utf8_text(data: &[u8]) -> Option<&str> {
    if data.contains(&0) {
        return None;
    }
    std::str::from_utf8(data).ok()
}

fn push_conflict_section(out: &mut String, text: &str) {
    out.push_str(text);
    if !text.is_empty() && !text.ends_with('\n') {
        out.push('\n');
    }
}

fn render_text_conflict(removes_texts: &[String], adds_texts: &[String]) -> Vec<u8> {
    let mut out = String::new();
    for (idx0, add_txt) in adds_texts.iter().enumerate() {
        let idx = idx0 + 1;
        if idx == 1 {
            out.push_str("<<<<<<< side 1\n");
            push_conflict_section(&mut out, add_txt);
            if !removes_texts.is_empty() {
                out.push_str("||||||| base\n");
                let joined = removes_texts.concat();
                push_conflict_section(&mut out, &joined);
            }
        } else if idx < adds_texts.len() {
            out.push_str(&format!("======= side {idx}\n"));
            push_conflict_section(&mut out, add_txt);
        } else {
            out.push_str("=======\n");
            push_conflict_section(&mut out, add_txt);
        }
    }
    out.push_str(&format!(">>>>>>> side {}\n", adds_texts.len()));
    out.into_bytes()
}

fn materialize_conflict_sidecars(
    engine: &Arc<ObjectEngine>,
    view_root: &Path,
    dst: &Path,
    adds: &[ConflictTerm],
    writable: bool,
    direct_in_stage: bool,
    force_replace_parents: bool,
) -> Result<()> {
    ensure_safe_parent_dir(view_root, dst, force_replace_parents)?;
    let leaf_name = dst
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("conflict");
    for (idx, term) in adds.iter().enumerate() {
        if term.kind().is_file()
            && let Some(d) = term.digest()
        {
            let sidecar = dst.with_file_name(format!("{leaf_name}.conflict-{}", idx + 1));
            remove_dest(&sidecar)?;
            let _ = materialize_blob(
                engine,
                d,
                &sidecar,
                term.kind().is_executable(),
                term.kind().is_chunked(),
                writable,
                direct_in_stage,
            )?;
        }
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn materialize_conflict_entry(
    engine: &Arc<ObjectEngine>,
    view_root: &Path,
    entry: &TreeEntry,
    dst: &Path,
    writable: bool,
    materialize_sides: bool,
    direct_in_stage: bool,
    force_replace_parents: bool,
) -> Result<ViewConflict> {
    let removes = entry.removes().to_vec();
    let adds = entry.adds().to_vec();

    if adds.len() >= 2
        && removes.iter().chain(adds.iter()).all(|t| {
            matches!(t.kind(), EntryKind::Blob | EntryKind::Executable) && t.digest().is_some()
        })
    {
        let mut rem_texts = Vec::with_capacity(removes.len());
        let mut add_texts = Vec::with_capacity(adds.len());
        let mut all_text = true;
        for term in &removes {
            let raw = engine.get(term.digest().expect("blob digest"), None)?;
            if let Some(s) = is_utf8_text(&raw) {
                rem_texts.push(s.to_owned());
            } else {
                all_text = false;
                break;
            }
        }
        if all_text {
            for term in &adds {
                let raw = engine.get(term.digest().expect("blob digest"), None)?;
                if let Some(s) = is_utf8_text(&raw) {
                    add_texts.push(s.to_owned());
                } else {
                    all_text = false;
                    break;
                }
            }
        }
        if all_text {
            let rendered = render_text_conflict(&rem_texts, &add_texts);
            ensure_safe_parent_dir(view_root, dst, force_replace_parents)?;
            remove_dest(dst)?;
            map_io(fs::write(dst, &rendered), "write_conflict", dst)?;
            let is_exec = adds.iter().all(|t| t.kind().is_executable());
            chmod_view_file(dst, is_exec, writable)?;
            let marker_digest = compute_digest_bytes(&rendered, engine.manifest().algorithm())?;
            return ViewConflict::new(removes, adds, Some(marker_digest));
        }
    }

    if adds.len() == 1
        && !removes.is_empty()
        && (adds[0].kind().is_file() || adds[0].kind() == EntryKind::Symlink)
    {
        ensure_safe_parent_dir(view_root, dst, force_replace_parents)?;
        remove_dest(dst)?;
        if adds[0].kind().is_file() {
            let is_exec = adds[0].kind().is_executable();
            let is_chunked = adds[0].kind().is_chunked();
            let d = *adds[0].digest().expect("blob digest");
            let _ = materialize_blob(
                engine,
                &d,
                dst,
                is_exec,
                is_chunked,
                writable,
                direct_in_stage,
            )?;
            return ViewConflict::new(removes, adds, (!is_chunked).then_some(d));
        }
        let target = adds[0].target().expect("symlink target").to_owned();
        check_symlink_contained(view_root, dst, &target)?;
        create_symlink(view_root, &target, dst)?;
        return ViewConflict::new(removes, adds, None);
    }

    if fs::symlink_metadata(dst).is_ok() {
        remove_dest(dst)?;
    }
    if materialize_sides {
        materialize_conflict_sidecars(
            engine,
            view_root,
            dst,
            &adds,
            writable,
            direct_in_stage,
            force_replace_parents,
        )?;
    }
    ViewConflict::new(removes, adds, None)
}

fn materialize_tree_recursive(
    engine: &Arc<ObjectEngine>,
    view_root: &Path,
    dir_digest: &[u8; DIGEST_SIZE],
    dst_dir: &Path,
    writable: bool,
    profile: Profile,
) -> Result<()> {
    let adapter = ReadOnlyBlockStore::new(engine);
    map_io(fs::create_dir_all(dst_dir), "create_dir_all", dst_dir)?;
    let entries = iter_directory(&adapter, dir_digest)?;
    let names: Vec<&str> = entries.iter().map(TreeEntry::name).collect();
    let mapping = if profile == Profile::Portable {
        escape_siblings(&names)?
    } else {
        names
            .iter()
            .map(|n| ((*n).to_owned(), (*n).to_owned()))
            .collect()
    };
    for entry in entries {
        let child_dst = dst_dir.join(&mapping[entry.name()]);
        if entry.kind().is_file() {
            let _ = materialize_blob(
                engine,
                entry.digest().expect("blob digest"),
                &child_dst,
                entry.kind().is_executable(),
                entry.kind().is_chunked(),
                writable,
                false,
            )?;
        } else if is_dir_kind(entry.kind()) {
            materialize_tree_recursive(
                engine,
                view_root,
                entry.digest().expect("dir digest"),
                &child_dst,
                writable,
                profile,
            )?;
        } else if entry.kind() == EntryKind::Symlink {
            let target = entry.target().expect("symlink target");
            check_symlink_contained(view_root, &child_dst, target)?;
            create_symlink(view_root, target, &child_dst)?;
        }
    }
    Ok(())
}

fn materialize_term(
    engine: &Arc<ObjectEngine>,
    view_root: &Path,
    term: &ConflictTerm,
    dst: &Path,
    writable: bool,
    profile: Profile,
) -> Result<()> {
    ensure_safe_parent_dir(view_root, dst, false)?;
    remove_dest(dst)?;
    if term.kind().is_file() {
        let _ = materialize_blob(
            engine,
            term.digest().expect("blob digest"),
            dst,
            term.kind().is_executable(),
            term.kind().is_chunked(),
            writable,
            false,
        )?;
    } else if term.kind() == EntryKind::Symlink {
        let target = term.target().expect("symlink target");
        check_symlink_contained(view_root, dst, target)?;
        create_symlink(view_root, target, dst)?;
    } else if is_dir_kind(term.kind()) {
        materialize_tree_recursive(
            engine,
            view_root,
            term.digest().expect("dir digest"),
            dst,
            writable,
            profile,
        )?;
    }
    Ok(())
}

fn is_conflict_unresolved(
    engine: &ObjectEngine,
    at: &Path,
    rel_path: &str,
    vc: &ViewConflict,
    disk_path: Option<&Path>,
) -> Result<bool> {
    let fallback;
    let p = match disk_path {
        Some(dp) => dp,
        None => {
            fallback = at.join(rel_path);
            &fallback
        }
    };
    let Ok(meta) = fs::symlink_metadata(p) else {
        return Ok(!(vc.adds().len() == 1 && vc.marker_digest().is_some()));
    };
    if meta.file_type().is_symlink() {
        if vc.adds().len() == 1 && vc.adds()[0].kind() == EntryKind::Symlink {
            let actual = fs::read_link(p)
                .ok()
                .and_then(|pb| pb.to_str().map(str::to_owned));
            return Ok(actual.as_deref() == vc.adds()[0].target());
        }
        return Ok(false);
    }
    if meta.is_dir() {
        return Ok(false);
    }
    let data = read_bytes_retry(p)?;
    let actual_digest = compute_digest_bytes(&data, engine.manifest().algorithm())?;
    if vc.marker_digest() == Some(&actual_digest) {
        return Ok(true);
    }
    Ok(find_subslice(&data, b"<<<<<<< side ") && find_subslice(&data, b">>>>>>> side "))
}

fn find_subslice(haystack: &[u8], needle: &[u8]) -> bool {
    haystack.windows(needle.len()).any(|w| w == needle)
}

pub(crate) fn read_view_marker(engine: &ObjectEngine, at: &Path) -> Result<ViewMarker> {
    let marker_path = at.join(VIEW_MARKER_NAME);
    if !marker_path.is_file() {
        return Err(StoreError::format(
            FormatErrorKind::ViewMissing,
            format!("view {} is missing {VIEW_MARKER_NAME}", at.display()),
        ));
    }
    let marker = ViewMarker::decode(&read_bytes_retry(&marker_path)?)?;
    if marker.store_id() != engine.manifest().store_id() {
        return Err(StoreError::format(
            FormatErrorKind::ViewMismatch,
            format!("view {} belongs to a different store", at.display()),
        ));
    }
    Ok(marker)
}

fn write_view_marker(at: &Path, marker: &ViewMarker) -> Result<()> {
    let marker_path = at.join(VIEW_MARKER_NAME);
    let mut staged = AtomicFile::new(&marker_path, Durability::Os)?;
    let sp = staged.staging_path().to_path_buf();
    map_io(staged.write_all(&marker.encode()), "write_view_marker", &sp)?;
    staged.commit()?;
    Ok(())
}

fn sync_view_record_conflicts(engine: &ObjectEngine, marker: &ViewMarker) -> Result<()> {
    let rel_key = format!("index/views/{}.cbor", marker.view_id());
    let Some(raw) = engine.tier_get_optional(&rel_key)? else {
        return Ok(());
    };
    let Ok(old) = ViewRecord::decode(&raw, engine.manifest().algorithm()) else {
        return Ok(());
    };
    let updated = ViewRecord::new(
        old.id(),
        old.at(),
        old.tree(),
        old.writable(),
        old.paths().to_vec(),
        marker.conflicts().clone(),
    )?;
    engine
        .tier()
        .put(&rel_key, &updated.encode(), false, None)?;
    Ok(())
}

fn stat_cache_rel_key(at: &Path) -> String {
    let resolved = canonicalize_view_target_path(at).unwrap_or_else(|_| at.to_path_buf());
    let mut hasher = Sha256::new();
    hasher.update(resolved.to_string_lossy().as_bytes());
    let digest: [u8; 32] = hasher.finalize().into();
    format!("index/stat/{}.cbor", hex_encode(&digest))
}

fn load_stat_cache(engine: &ObjectEngine, at: &Path) -> (BTreeMap<String, StatCacheEntry>, u64) {
    let rel_key = stat_cache_rel_key(at);
    match engine
        .tier_get_optional(&rel_key)
        .ok()
        .flatten()
        .and_then(|raw| StatCache::decode_lossy(&raw))
    {
        Some(sc) => (sc.entries, sc.synced_at_ns),
        None => (BTreeMap::new(), 0),
    }
}

fn save_stat_cache(
    engine: &ObjectEngine,
    at: &Path,
    entries: BTreeMap<String, StatCacheEntry>,
    synced_at_ns: u64,
) -> Result<()> {
    let rel_key = stat_cache_rel_key(at);
    let cache = StatCache {
        synced_at_ns,
        entries,
    };
    engine.tier().put(&rel_key, &cache.encode(), false, None)?;
    Ok(())
}

fn bytes_match_recipe_strict(
    engine: &Arc<ObjectEngine>,
    expected_digest: &[u8; DIGEST_SIZE],
    file_path: &Path,
) -> Result<bool> {
    let raw = engine.get(expected_digest, None)?;
    let recipe = Recipe::decode(&raw)?;
    let mut ends = Vec::with_capacity(recipe.segments().len());
    let mut acc = 0u64;
    for seg in recipe.segments() {
        acc = acc.saturating_add(seg.span_len());
        ends.push(acc);
    }
    let mut file = open_readonly_shared(file_path)?;
    let mut a = vec![0u8; COMPARE_CHUNK_BYTES];
    let mut b = vec![0u8; COMPARE_CHUNK_BYTES];
    let mut offset = 0u64;
    loop {
        let na = engine.read_recipe_slice(&recipe, &ends, offset, &mut a, None)?;
        let nb = map_io(
            read_full_chunk(&mut file, &mut b),
            "read_view_file",
            file_path,
        )?;
        if na != nb || a[..na] != b[..nb] {
            return Ok(false);
        }
        if na == 0 {
            return Ok(true);
        }
        offset += na as u64;
    }
}

fn read_full_chunk(r: &mut dyn Read, buf: &mut [u8]) -> io::Result<usize> {
    let mut total = 0usize;
    while total < buf.len() {
        let n = r.read(&mut buf[total..])?;
        if n == 0 {
            break;
        }
        total += n;
    }
    Ok(total)
}

fn decode_aliases_raw(raw_opt: Option<&[u8]>) -> Result<BTreeMap<String, Vec<u8>>> {
    let Some(raw) = raw_opt else {
        return Ok(BTreeMap::new());
    };
    let mut r = Reader::new(raw);
    let mut map = r.read_map().expect("pre-validated entry aliases map");
    let mut out = BTreeMap::new();
    while let Some((k, v)) = map.next_entry().expect("pre-validated entry aliases pair") {
        let bytes = v.read_bytes().expect("pre-validated entry alias bytes");
        out.insert(k.to_owned(), bytes.to_vec());
    }
    map.finish().expect("pre-validated entry aliases finish");
    Ok(out)
}

/// Borrowed or prolly-leaf-decoded view over a single base-tree directory entry yielded by
/// [`BaseDirCursor`].
enum BaseEntryView<'a> {
    Flat(EntryRef<'a>),
    Prolly(TreeEntry),
}

impl BaseEntryView<'_> {
    #[inline]
    fn name(&self) -> &str {
        match self {
            Self::Flat(er) => er.name(),
            Self::Prolly(te) => te.name(),
        }
    }

    #[inline]
    fn kind(&self) -> EntryKind {
        match self {
            Self::Flat(er) => er.kind(),
            Self::Prolly(te) => te.kind(),
        }
    }

    #[inline]
    fn size(&self) -> u64 {
        match self {
            Self::Flat(er) => er.size(),
            Self::Prolly(te) => te.size(),
        }
    }

    #[inline]
    fn digest(&self) -> Option<&[u8; DIGEST_SIZE]> {
        match self {
            Self::Flat(er) => er.digest(),
            Self::Prolly(te) => te.digest(),
        }
    }

    #[inline]
    fn target(&self) -> Option<&str> {
        match self {
            Self::Flat(er) => er.target(),
            Self::Prolly(te) => te.target(),
        }
    }

    fn aliases(&self) -> Result<BTreeMap<String, Vec<u8>>> {
        match self {
            Self::Flat(er) => decode_aliases_raw(er.aliases_raw()),
            Self::Prolly(te) => Ok(te.aliases().clone()),
        }
    }

    fn to_tree_entry(&self) -> Result<TreeEntry> {
        match self {
            Self::Flat(er) => er.to_owned_entry(),
            Self::Prolly(te) => Ok(te.clone()),
        }
    }
}

struct ProllySpineFrame {
    raw: Vec<u8>,
    pos: usize,
    end: usize,
    remaining: usize,
}

/// Forward lockstep cursor over an `SRT1` ([`TreeRef`]) or `SRP1` ([`ProllyNodeRef`])
/// directory root with zero per-entry heap allocations on `SRT1` and lazy leaf-by-leaf
/// block reads on `SRP1`.
enum BaseDirCursor {
    Flat {
        raw: Vec<u8>,
        pos: usize,
        end: usize,
        remaining: usize,
    },
    Prolly {
        spine: Vec<ProllySpineFrame>,
        leaf_raw: Vec<u8>,
        leaf_pos: usize,
        leaf_end: usize,
        leaf_remaining: usize,
        current: Option<Box<TreeEntry>>,
    },
}

impl BaseDirCursor {
    fn open(blocks: &dyn BlockStore, dir_digest: Option<&[u8; DIGEST_SIZE]>) -> Result<Self> {
        let Some(d) = dir_digest else {
            return Ok(Self::Flat {
                raw: Vec::new(),
                pos: 0,
                end: 0,
                remaining: 0,
            });
        };
        let raw = blocks.get_block(d)?;
        if is_flat_tree_bytes(&raw) {
            let tr = TreeRef::new(&raw, Profile::Permissive)?;
            let (pos, end, remaining) = tr.raw_bounds();
            return Ok(Self::Flat {
                raw,
                pos,
                end,
                remaining,
            });
        }

        let mut spine = Vec::new();
        let mut cur_raw = raw;
        loop {
            let nr = ProllyNodeRef::new(&cur_raw)?;
            let (mut pos, mut end, mut remaining) = nr.raw_bounds();
            if nr.level() == 0 {
                let mut current = None;
                advance_prolly_state(
                    blocks,
                    &mut spine,
                    &mut cur_raw,
                    &mut pos,
                    &mut end,
                    &mut remaining,
                    &mut current,
                )?;
                return Ok(Self::Prolly {
                    spine,
                    leaf_raw: cur_raw,
                    leaf_pos: pos,
                    leaf_end: end,
                    leaf_remaining: remaining,
                    current,
                });
            }
            let (child, consumed) = next_validated_prolly_child(&cur_raw[pos..end]);
            let first_child = *child.child;
            spine.push(ProllySpineFrame {
                raw: cur_raw,
                pos: pos + consumed,
                end,
                remaining: remaining - 1,
            });
            cur_raw = blocks.get_block(&first_child)?;
        }
    }

    fn peek(&self) -> Option<BaseEntryView<'_>> {
        match self {
            Self::Flat {
                raw,
                pos,
                end,
                remaining,
            } => {
                if *remaining == 0 {
                    return None;
                }
                let (er, _) = next_validated_tree_entry(&raw[*pos..*end]);
                Some(BaseEntryView::Flat(er))
            }
            Self::Prolly { current, .. } => current.as_deref().cloned().map(BaseEntryView::Prolly),
        }
    }

    fn step(&mut self, blocks: &dyn BlockStore) -> Result<()> {
        match self {
            Self::Flat {
                raw,
                pos,
                end,
                remaining,
            } => {
                let (_, consumed) = next_validated_tree_entry(&raw[*pos..*end]);
                *pos += consumed;
                *remaining -= 1;
                Ok(())
            }
            Self::Prolly {
                spine,
                leaf_raw,
                leaf_pos,
                leaf_end,
                leaf_remaining,
                current,
            } => advance_prolly_state(
                blocks,
                spine,
                leaf_raw,
                leaf_pos,
                leaf_end,
                leaf_remaining,
                current,
            ),
        }
    }
}

fn advance_prolly_state(
    blocks: &dyn BlockStore,
    spine: &mut Vec<ProllySpineFrame>,
    leaf_raw: &mut Vec<u8>,
    leaf_pos: &mut usize,
    leaf_end: &mut usize,
    leaf_remaining: &mut usize,
    current: &mut Option<Box<TreeEntry>>,
) -> Result<()> {
    while *leaf_remaining == 0 {
        let Some(top) = spine.last_mut() else {
            *current = None;
            return Ok(());
        };
        if top.remaining == 0 {
            spine.pop();
            continue;
        }
        let (child, consumed) = next_validated_prolly_child(&top.raw[top.pos..top.end]);
        let next_d = *child.child;
        top.pos += consumed;
        top.remaining -= 1;

        let mut next_raw = blocks.get_block(&next_d)?;
        loop {
            let nr = ProllyNodeRef::new(&next_raw)?;
            let (pos, end, rem) = nr.raw_bounds();
            if nr.level() == 0 {
                *leaf_raw = next_raw;
                *leaf_pos = pos;
                *leaf_end = end;
                *leaf_remaining = rem;
                break;
            }
            let (sub_child, sub_consumed) = next_validated_prolly_child(&next_raw[pos..end]);
            let sub_d = *sub_child.child;
            spine.push(ProllySpineFrame {
                raw: next_raw,
                pos: pos + sub_consumed,
                end,
                remaining: rem - 1,
            });
            next_raw = blocks.get_block(&sub_d)?;
        }
    }

    let (k, v, consumed) = next_validated_prolly_leaf(&leaf_raw[*leaf_pos..*leaf_end]);
    *leaf_pos += consumed;
    *leaf_remaining -= 1;
    *current = Some(Box::new(TreeEntry::decode_prolly_entry(
        k,
        v,
        Profile::Permissive,
    )?));
    Ok(())
}

struct DiskBatchItem {
    logical_name: String,
    child_path: PathBuf,
    meta: fs::Metadata,
    kind: DiskEntryKind,
    size: u64,
}

/// Read `disk_dir`, unescape filenames to logical UTF-8 names, classify `DiskEntryKind`
/// from `symlink_metadata`, and sort strictly by logical UTF-8 bytes.
fn read_sorted_logical_dir(
    disk_dir: &Path,
    is_root: bool,
    allow_names: Option<&BTreeSet<&str>>,
    should_unescape: bool,
    profile: Profile,
) -> Result<Vec<DiskBatchItem>> {
    let mut items = Vec::new();
    for entry_res in map_io(fs::read_dir(disk_dir), "read_dir", disk_dir)? {
        let entry = map_io(entry_res, "read_dir_entry", disk_dir)?;
        let fname = entry.file_name();
        let child_path = entry.path();
        let disk_name = path_to_utf8(Path::new(&fname), &child_path)?;
        if is_root {
            if disk_name == VIEW_MARKER_NAME {
                continue;
            }
            if let Some(allow) = allow_names
                && !allow.contains(disk_name)
            {
                continue;
            }
        }
        let logical_name = decode_entry_name(disk_name, should_unescape, profile)?;
        let meta = map_io(fs::symlink_metadata(&child_path), "lstat", &child_path)?;
        let ft = meta.file_type();
        let kind = if ft.is_symlink() {
            DiskEntryKind::Symlink
        } else if meta.is_dir() {
            DiskEntryKind::Directory
        } else if meta.is_file() {
            if file_is_executable(&meta) {
                DiskEntryKind::Executable
            } else {
                DiskEntryKind::File
            }
        } else {
            DiskEntryKind::Other
        };
        let size = if meta.is_file() { meta.len() } else { 0 };
        items.push(DiskBatchItem {
            logical_name,
            child_path,
            meta,
            kind,
            size,
        });
    }
    items.sort_by(|a, b| a.logical_name.as_bytes().cmp(b.logical_name.as_bytes()));
    for win in items.windows(2) {
        if win[0].logical_name == win[1].logical_name {
            return Err(StoreError::format(
                FormatErrorKind::DuplicateEntry,
                format!(
                    "duplicate logical name {:?} in {}",
                    win[0].logical_name,
                    disk_dir.display()
                ),
            ));
        }
    }
    Ok(items)
}

fn base_entry_in_sparse_scope(rel: &str, is_dir: bool, norm_paths: &[String]) -> bool {
    if norm_paths.is_empty() {
        return true;
    }
    if matches_sparse_target(rel, norm_paths) {
        return true;
    }
    is_dir && is_sparse_ancestor(rel, norm_paths)
}

struct StatusWalkCtx<'a, 'f> {
    engine: &'a Arc<ObjectEngine>,
    blocks: ReadOnlyBlockStore<'a>,
    at: &'a Path,
    profile: Profile,
    norm_paths: &'a [String],
    marker_conflicts: &'a BTreeMap<String, ViewConflict>,
    cached: &'a BTreeMap<String, StatCacheEntry>,
    synced_at_ns: u64,
    filter: Option<&'f mut dyn WalkFilter>,
    added: Vec<String>,
    modified: Vec<String>,
    removed: Vec<String>,
    conflicts: Vec<String>,
    quarantined: Vec<QuarantinedPath>,
}

impl StatusWalkCtx<'_, '_> {
    fn record_removed_base_subtree(
        &mut self,
        dir_digest: &[u8; DIGEST_SIZE],
        prefix: &str,
    ) -> Result<()> {
        let mut cursor = BaseDirCursor::open(&self.blocks, Some(dir_digest))?;
        while let Some(be) = cursor.peek() {
            let rel = join_rel(prefix, be.name());
            let kind = be.kind();
            let sub_d = be.digest().copied();
            cursor.step(&self.blocks)?;
            if !base_entry_in_sparse_scope(&rel, is_dir_kind(kind), self.norm_paths) {
                continue;
            }
            if let Some(vc) = self.marker_conflicts.get(&rel) {
                if is_conflict_unresolved(self.engine, self.at, &rel, vc, None)? {
                    self.conflicts.push(rel);
                } else {
                    self.removed.push(rel);
                }
            } else if is_dir_kind(kind) {
                let sd = sub_d.expect("directory entry carries digest");
                self.record_removed_base_subtree(&sd, &rel)?;
            } else if is_materialisable_leaf_kind(kind) {
                self.removed.push(rel);
            }
        }
        Ok(())
    }

    fn compare_tracked_leaf(
        &mut self,
        rel: &str,
        disk: &DiskBatchItem,
        base: &BaseEntryView<'_>,
    ) -> Result<()> {
        if base.kind() == EntryKind::Symlink {
            let link_ok = disk.kind == DiskEntryKind::Symlink
                && fs::read_link(&disk.child_path)
                    .ok()
                    .and_then(|pb| pb.to_str().map(str::to_owned))
                    .as_deref()
                    == base.target();
            if !link_ok {
                self.modified.push(rel.to_owned());
            }
            return Ok(());
        }
        if !matches!(disk.kind, DiskEntryKind::File | DiskEntryKind::Executable) {
            self.modified.push(rel.to_owned());
            return Ok(());
        }
        let Some(exp_digest) = base.digest() else {
            self.modified.push(rel.to_owned());
            return Ok(());
        };
        let base_exec = base.kind().is_executable();
        let base_chunked = base.kind().is_chunked();
        #[cfg(unix)]
        let is_exec = disk.kind == DiskEntryKind::Executable;
        #[cfg(not(unix))]
        let is_exec = base_exec;

        if is_exec != base_exec || disk.size != base.size() {
            self.modified.push(rel.to_owned());
            return Ok(());
        }
        if let Some(prev) = self.cached.get(rel)
            && prev.chunked == base_chunked
            && stat_entry_matches(&disk.meta, prev, is_exec, self.synced_at_ns)
            && &prev.digest == exp_digest
        {
            return Ok(());
        }
        if base_chunked {
            if bytes_match_recipe_strict(self.engine, exp_digest, &disk.child_path)? {
                return Ok(());
            }
        } else {
            let mut fh = open_readonly_shared(&disk.child_path)?;
            let actual = digest_stream(&mut fh, self.engine.manifest().algorithm())?;
            if actual.as_bytes() == exp_digest {
                return Ok(());
            }
        }
        self.modified.push(rel.to_owned());
        Ok(())
    }

    fn walk_dir(
        &mut self,
        disk_dir: &Path,
        rel_prefix: &str,
        base_dir: Option<&[u8; DIGEST_SIZE]>,
        tracked_only: bool,
    ) -> Result<()> {
        let entered = if !tracked_only && let Some(ref mut f) = self.filter {
            f.enter_dir(rel_prefix, disk_dir)?;
            true
        } else {
            false
        };

        let res = (|| -> Result<()> {
            let disk_items = read_sorted_logical_dir(
                disk_dir,
                disk_dir == self.at,
                None,
                self.profile == Profile::Portable,
                self.profile,
            )?;
            let mut di = 0usize;
            let mut base_cursor = BaseDirCursor::open(&self.blocks, base_dir)?;

            loop {
                while let Some(be) = base_cursor.peek() {
                    let check_rel = join_rel(rel_prefix, be.name());
                    if !base_entry_in_sparse_scope(
                        &check_rel,
                        is_dir_kind(be.kind()),
                        self.norm_paths,
                    ) {
                        base_cursor.step(&self.blocks)?;
                    } else {
                        break;
                    }
                }

                let disk_opt = disk_items.get(di);
                let base_opt = base_cursor.peek();
                let cmp = match (disk_opt, &base_opt) {
                    (Some(d), Some(b)) => d.logical_name.as_bytes().cmp(b.name().as_bytes()),
                    (Some(_), None) => std::cmp::Ordering::Less,
                    (None, Some(_)) => std::cmp::Ordering::Greater,
                    (None, None) => break,
                };

                match cmp {
                    std::cmp::Ordering::Greater => {
                        let be = base_opt.expect("base present");
                        let rel = join_rel(rel_prefix, be.name());
                        let kind = be.kind();
                        let sub_d = be.digest().copied();
                        base_cursor.step(&self.blocks)?;

                        if let Some(vc) = self.marker_conflicts.get(&rel) {
                            if is_conflict_unresolved(self.engine, self.at, &rel, vc, None)? {
                                self.conflicts.push(rel);
                            } else {
                                self.removed.push(rel);
                            }
                        } else if is_dir_kind(kind) {
                            let sd = sub_d.expect("directory entry carries digest");
                            self.record_removed_base_subtree(&sd, &rel)?;
                        } else if is_materialisable_leaf_kind(kind) {
                            self.removed.push(rel);
                        }
                    }
                    std::cmp::Ordering::Less => {
                        let d_item = disk_opt.expect("disk present");
                        di += 1;
                        let rel = join_rel(rel_prefix, &d_item.logical_name);

                        if let Some(vc) = self.marker_conflicts.get(&rel) {
                            if is_conflict_unresolved(
                                self.engine,
                                self.at,
                                &rel,
                                vc,
                                Some(&d_item.child_path),
                            )? {
                                self.conflicts.push(rel);
                            } else {
                                self.modified.push(rel);
                            }
                            continue;
                        }
                        if tracked_only {
                            continue;
                        }
                        if let Some(ref f) = self.filter {
                            match f.classify(&rel, &d_item.logical_name, d_item.kind, d_item.size) {
                                FilterDecision::Ignore => continue,
                                FilterDecision::Quarantine { reason } => {
                                    self.quarantined.push(QuarantinedPath { path: rel, reason });
                                    continue;
                                }
                                FilterDecision::Include => {}
                            }
                        }
                        if d_item.kind == DiskEntryKind::Directory {
                            self.walk_dir(&d_item.child_path, &rel, None, false)?;
                        } else if matches!(
                            d_item.kind,
                            DiskEntryKind::File
                                | DiskEntryKind::Executable
                                | DiskEntryKind::Symlink
                        ) {
                            self.added.push(rel);
                        }
                    }
                    std::cmp::Ordering::Equal => {
                        let d_item = disk_opt.expect("disk present");
                        di += 1;
                        let be = base_opt.expect("base present");
                        let rel = join_rel(rel_prefix, &d_item.logical_name);

                        if let Some(vc) = self.marker_conflicts.get(&rel) {
                            base_cursor.step(&self.blocks)?;
                            if is_conflict_unresolved(
                                self.engine,
                                self.at,
                                &rel,
                                vc,
                                Some(&d_item.child_path),
                            )? {
                                self.conflicts.push(rel);
                            } else {
                                self.modified.push(rel);
                            }
                            continue;
                        }

                        if is_dir_kind(be.kind()) {
                            let sub_d = be.digest().copied();
                            base_cursor.step(&self.blocks)?;
                            if d_item.kind == DiskEntryKind::Directory {
                                let child_tracked_only = if tracked_only {
                                    true
                                } else if let Some(ref f) = self.filter {
                                    !matches!(
                                        f.classify(
                                            &rel,
                                            &d_item.logical_name,
                                            DiskEntryKind::Directory,
                                            0
                                        ),
                                        FilterDecision::Include
                                    )
                                } else {
                                    false
                                };
                                self.walk_dir(
                                    &d_item.child_path,
                                    &rel,
                                    sub_d.as_ref(),
                                    child_tracked_only,
                                )?;
                            } else {
                                let sd = sub_d.expect("directory entry carries digest");
                                self.record_removed_base_subtree(&sd, &rel)?;
                                if matches!(
                                    d_item.kind,
                                    DiskEntryKind::File
                                        | DiskEntryKind::Executable
                                        | DiskEntryKind::Symlink
                                ) {
                                    self.added.push(rel);
                                }
                            }
                        } else {
                            // Tracked non-directory entry ALWAYS wins over WalkFilter!
                            self.compare_tracked_leaf(&rel, d_item, &be)?;
                            base_cursor.step(&self.blocks)?;
                        }
                    }
                }
            }
            Ok(())
        })();

        if entered && let Some(ref mut f) = self.filter {
            f.leave_dir();
        }
        res
    }
}

pub(crate) fn status_at(
    engine: &Arc<ObjectEngine>,
    at: &Path,
    profile: Profile,
    filter: Option<&mut dyn WalkFilter>,
) -> Result<ViewStatus> {
    let marker = read_view_marker(engine, at)?;
    let (cached, synced_at_ns) = load_stat_cache(engine, at);
    let mut ctx = StatusWalkCtx {
        engine,
        blocks: ReadOnlyBlockStore::new(engine),
        at,
        profile,
        norm_paths: marker.paths(),
        marker_conflicts: marker.conflicts(),
        cached: &cached,
        synced_at_ns,
        filter,
        added: Vec::new(),
        modified: Vec::new(),
        removed: Vec::new(),
        conflicts: Vec::new(),
        quarantined: Vec::new(),
    };
    ctx.walk_dir(at, "", Some(marker.root()), false)?;
    ctx.added.sort_by(|a, b| a.as_bytes().cmp(b.as_bytes()));
    ctx.modified.sort_by(|a, b| a.as_bytes().cmp(b.as_bytes()));
    ctx.removed.sort_by(|a, b| a.as_bytes().cmp(b.as_bytes()));
    ctx.conflicts.sort_by(|a, b| a.as_bytes().cmp(b.as_bytes()));
    ctx.quarantined
        .sort_by(|a, b| a.path.as_bytes().cmp(b.path.as_bytes()));
    Ok(ViewStatus {
        added: ctx.added,
        modified: ctx.modified,
        removed: ctx.removed,
        conflicts: ctx.conflicts,
        quarantined: ctx.quarantined,
    })
}

struct BlobTask {
    rel_raw: String,
    digest: [u8; DIGEST_SIZE],
    dst: PathBuf,
    executable: bool,
    is_chunked: bool,
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn create_view_at(
    engine: &Arc<ObjectEngine>,
    root_digest: &[u8; DIGEST_SIZE],
    at: &Path,
    writable: bool,
    profile: Profile,
    max_workers: usize,
    view_id: Option<&str>,
    paths: Option<&[String]>,
    materialize_sides: bool,
) -> Result<(ViewMarker, ViewStats)> {
    let norm_paths = normalize_sparse_paths(paths)?;
    if fs::symlink_metadata(at).is_ok() {
        return Err(StoreError::format(
            FormatErrorKind::ViewExists,
            format!("view destination {} already exists", at.display()),
        ));
    }
    let vid = match view_id {
        Some(id) => id.to_owned(),
        None => engine.random_hex_id(16),
    };
    let staged_dir = AtomicDir::new(at, engine.durability().to_os_durability())?;
    let stage = staged_dir.staging_path().to_path_buf();
    let adapter = ReadOnlyBlockStore::new(engine);

    let mut stats = ViewStats::default();
    let mut blob_tasks = Vec::new();
    let mut link_tasks: Vec<(PathBuf, String)> = Vec::new();
    let mut conflicts_map = BTreeMap::new();

    #[expect(clippy::too_many_arguments)]
    fn walk_stage(
        engine: &Arc<ObjectEngine>,
        adapter: &ReadOnlyBlockStore<'_>,
        stage_root: &Path,
        final_at: &Path,
        dir_digest: &[u8; DIGEST_SIZE],
        dst_dir: &Path,
        rel_raw_prefix: &str,
        rel_disk_prefix: &str,
        writable: bool,
        profile: Profile,
        materialize_sides: bool,
        norm_paths: &[String],
        stats: &mut ViewStats,
        blob_tasks: &mut Vec<BlobTask>,
        link_tasks: &mut Vec<(PathBuf, String)>,
        conflicts_map: &mut BTreeMap<String, ViewConflict>,
    ) -> Result<()> {
        let entries = iter_directory(adapter, dir_digest)?;
        let names: Vec<&str> = entries.iter().map(TreeEntry::name).collect();
        let mapping = if profile == Profile::Portable {
            escape_siblings(&names)?
        } else {
            names
                .iter()
                .map(|n| ((*n).to_owned(), (*n).to_owned()))
                .collect()
        };

        for entry in entries {
            let disk_name = &mapping[entry.name()];
            let rel_raw = join_rel(rel_raw_prefix, entry.name());
            let rel_disk = join_rel(rel_disk_prefix, disk_name);

            let ancestor = if !norm_paths.is_empty() {
                let matched = matches_sparse_target(&rel_raw, norm_paths);
                if is_dir_kind(entry.kind()) {
                    let anc = !matched && is_sparse_ancestor(&rel_raw, norm_paths);
                    if !matched && !anc {
                        continue;
                    }
                    anc
                } else {
                    if !matched {
                        continue;
                    }
                    false
                }
            } else {
                false
            };

            if disk_name != entry.name() {
                stats.escaped.insert(rel_raw.clone(), rel_disk.clone());
            }
            let dst = dst_dir.join(disk_name);
            if !ancestor {
                let mut final_full = final_at.to_path_buf();
                for seg in rel_disk.split('/') {
                    final_full.push(seg);
                }
                if final_full.to_string_lossy().len() > WINDOWS_MAX_PATH {
                    stats.over_limit.push(rel_disk.clone());
                }
            }

            if entry.kind().is_file() {
                map_io(fs::create_dir_all(dst_dir), "create_dir_all", dst_dir)?;
                blob_tasks.push(BlobTask {
                    rel_raw,
                    digest: *entry.digest().expect("blob digest"),
                    dst,
                    executable: entry.kind().is_executable(),
                    is_chunked: entry.kind().is_chunked(),
                });
                stats.entries += 1;
            } else if is_dir_kind(entry.kind()) {
                if !ancestor {
                    map_io(fs::create_dir_all(&dst), "create_dir_all", &dst)?;
                }
                walk_stage(
                    engine,
                    adapter,
                    stage_root,
                    final_at,
                    entry.digest().expect("dir digest"),
                    &dst,
                    &rel_raw,
                    &rel_disk,
                    writable,
                    profile,
                    materialize_sides,
                    norm_paths,
                    stats,
                    blob_tasks,
                    link_tasks,
                    conflicts_map,
                )?;
            } else if entry.kind() == EntryKind::Symlink {
                map_io(fs::create_dir_all(dst_dir), "create_dir_all", dst_dir)?;
                link_tasks.push((dst, entry.target().expect("symlink target").to_owned()));
                stats.entries += 1;
                stats.symlinks += 1;
            } else if entry.kind() == EntryKind::Conflict {
                let vc = materialize_conflict_entry(
                    engine,
                    stage_root,
                    &entry,
                    &dst,
                    writable,
                    materialize_sides,
                    true,
                    false,
                )?;
                conflicts_map.insert(rel_raw, vc);
                stats.entries += 1;
                stats.conflicts += 1;
            } else {
                stats.parked += 1;
            }
        }
        Ok(())
    }

    walk_stage(
        engine,
        &adapter,
        &stage,
        at,
        root_digest,
        &stage,
        "",
        "",
        writable,
        profile,
        materialize_sides,
        &norm_paths,
        &mut stats,
        &mut blob_tasks,
        &mut link_tasks,
        &mut conflicts_map,
    )?;

    for (link_dst, target) in &link_tasks {
        check_symlink_contained(&stage, link_dst, target)?;
        create_symlink(&stage, target, link_dst)?;
    }
    for (link_dst, target) in &link_tasks {
        check_symlink_contained(&stage, link_dst, target)?;
    }

    let workers = max_workers.max(1).min(blob_tasks.len().max(1));
    let next_idx = std::sync::atomic::AtomicUsize::new(0);
    let results_mu: Mutex<Vec<(String, MadeRung, StatCacheEntry)>> =
        Mutex::new(Vec::with_capacity(blob_tasks.len()));
    let err_mu: Mutex<Option<StoreError>> = Mutex::new(None);

    if workers <= 1 || blob_tasks.len() <= 1 {
        let mut local_out = Vec::with_capacity(blob_tasks.len());
        for task in &blob_tasks {
            let rung = materialize_blob(
                engine,
                &task.digest,
                &task.dst,
                task.executable,
                task.is_chunked,
                writable,
                true,
            )?;
            let meta = map_io(fs::symlink_metadata(&task.dst), "lstat", &task.dst)?;
            local_out.push((
                task.rel_raw.clone(),
                rung,
                make_stat_entry(&meta, task.digest, task.executable, task.is_chunked),
            ));
        }
        *results_mu.lock().expect("results mutex") = local_out;
    } else {
        thread::scope(|s| {
            for _ in 0..workers {
                s.spawn(|| {
                    let mut worker_out = Vec::new();
                    while err_mu.lock().expect("err mutex").is_none() {
                        let i = next_idx.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                        let Some(task) = blob_tasks.get(i) else {
                            break;
                        };
                        match materialize_blob(
                            engine,
                            &task.digest,
                            &task.dst,
                            task.executable,
                            task.is_chunked,
                            writable,
                            true,
                        )
                        .and_then(|rung| {
                            let meta = map_io(fs::symlink_metadata(&task.dst), "lstat", &task.dst)?;
                            Ok((rung, meta))
                        }) {
                            Ok((rung, meta)) => {
                                worker_out.push((
                                    task.rel_raw.clone(),
                                    rung,
                                    make_stat_entry(
                                        &meta,
                                        task.digest,
                                        task.executable,
                                        task.is_chunked,
                                    ),
                                ));
                            }
                            Err(e) => {
                                let mut slot = err_mu.lock().expect("err mutex");
                                if slot.is_none() {
                                    *slot = Some(e);
                                }
                                break;
                            }
                        }
                    }
                    results_mu.lock().expect("results mutex").extend(worker_out);
                });
            }
        });
    }

    if let Some(err) = err_mu.into_inner().expect("err mutex") {
        return Err(err);
    }

    let mut seeded_cache = BTreeMap::new();
    for (rel_raw, rung, stat_entry) in results_mu.into_inner().expect("results mutex") {
        stats.record_rung(rung);
        seeded_cache.insert(rel_raw, stat_entry);
    }

    let marker = ViewMarker::new(
        &vid,
        *root_digest,
        *engine.manifest().store_id(),
        writable,
        norm_paths,
        conflicts_map,
    )?;
    let stage_marker = stage.join(VIEW_MARKER_NAME);
    map_io(
        fs::write(&stage_marker, marker.encode()),
        "write_view_marker",
        &stage_marker,
    )?;
    if !writable {
        seal_dirs_readonly_recursive(&stage)?;
    }
    staged_dir.commit_new()?;
    save_stat_cache(engine, at, seeded_cache, current_epoch_ns())?;
    Ok((marker, stats))
}

fn flatten_expected(
    engine: &ObjectEngine,
    root_digest: &[u8; DIGEST_SIZE],
    norm_paths: &[String],
) -> Result<BTreeMap<String, TreeEntry>> {
    let adapter = ReadOnlyBlockStore::new(engine);
    let mut out = BTreeMap::new();
    fn walk(
        adapter: &ReadOnlyBlockStore<'_>,
        dir_digest: &[u8; DIGEST_SIZE],
        prefix: &str,
        norm_paths: &[String],
        out: &mut BTreeMap<String, TreeEntry>,
    ) -> Result<()> {
        for entry in iter_directory(adapter, dir_digest)? {
            let rel = join_rel(prefix, entry.name());
            if !base_entry_in_sparse_scope(&rel, is_dir_kind(entry.kind()), norm_paths) {
                continue;
            }
            if is_dir_kind(entry.kind()) {
                walk(
                    adapter,
                    entry.digest().expect("dir digest"),
                    &rel,
                    norm_paths,
                    out,
                )?;
            } else if is_materialisable_leaf_kind(entry.kind()) {
                out.insert(rel, entry);
            }
        }
        Ok(())
    }
    walk(&adapter, root_digest, "", norm_paths, &mut out)?;
    Ok(out)
}

fn check_no_untracked_dir_entries(at: &Path, target: &Path, rel: &str, force: bool) -> Result<()> {
    if !force
        && is_real_dir(target)
        && fs::read_dir(target)
            .ok()
            .is_some_and(|mut rd| rd.next().is_some())
    {
        return Err(StoreError::format(
            FormatErrorKind::DirtyView,
            format!(
                "view {} has untracked entries inside directory {rel}",
                at.display()
            ),
        ));
    }
    Ok(())
}

pub(crate) fn update_view_at(
    engine: &Arc<ObjectEngine>,
    at: &Path,
    target_root: &[u8; DIGEST_SIZE],
    paths: Option<&[String]>,
    force: bool,
    profile: Profile,
    materialize_sides: bool,
) -> Result<(ViewMarker, ViewStats)> {
    let marker = read_view_marker(engine, at)?;
    let new_paths = match paths {
        Some(explicit) => normalize_sparse_paths(Some(explicit))?,
        None => marker.paths().to_vec(),
    };
    let st = status_at(engine, at, profile, None)?;
    let (old_cache, _) = load_stat_cache(engine, at);

    let mut to_remove = BTreeSet::new();
    let mut to_write: BTreeMap<String, TreeEntry> = BTreeMap::new();
    let mut new_conflicts: BTreeMap<String, ViewConflict>;

    if new_paths == marker.paths() {
        let filter_paths = (!new_paths.is_empty()).then_some(new_paths.as_slice());
        let deltas =
            diff_trees_scoped(engine, Some(marker.root()), Some(target_root), filter_paths)?;
        for delta in deltas {
            if delta.kind == crate::prolly_map::DiffKind::Removed {
                to_remove.insert(delta.path);
            } else {
                let ne = delta
                    .new
                    .expect("added or modified tree delta carries new entry");
                to_write.insert(delta.path, ne);
            }
        }
        new_conflicts = marker
            .conflicts()
            .iter()
            .filter(|(k, _)| !to_remove.contains(*k) && !to_write.contains_key(*k))
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
    } else {
        let old_exp = flatten_expected(engine, marker.root(), marker.paths())?;
        let new_exp = flatten_expected(engine, target_root, &new_paths)?;
        for rel in old_exp.keys() {
            if !new_exp.contains_key(rel) {
                to_remove.insert(rel.clone());
            }
        }
        for (rel, entry) in &new_exp {
            if old_exp.get(rel) != Some(entry) {
                to_write.insert(rel.clone(), entry.clone());
            }
        }
        new_conflicts = marker
            .conflicts()
            .iter()
            .filter(|(k, _)| new_exp.contains_key(*k) && !to_write.contains_key(*k))
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
    }

    let dirty: Vec<&str> = st
        .modified
        .iter()
        .chain(st.added.iter())
        .chain(st.removed.iter())
        .chain(st.conflicts.iter())
        .map(String::as_str)
        .chain(st.quarantined.iter().map(|q| q.path.as_str()))
        .collect();
    let paths_overlap_ancestry = |a: &str, b: &str| -> bool {
        a == b
            || (a.len() > b.len() && a.starts_with(b) && a.as_bytes()[b.len()] == b'/')
            || (b.len() > a.len() && b.starts_with(a) && b.as_bytes()[a.len()] == b'/')
    };
    let mut blocking: Vec<&str> = to_remove
        .iter()
        .chain(to_write.keys())
        .map(String::as_str)
        .filter(|p| dirty.iter().any(|d| paths_overlap_ancestry(p, d)))
        .collect();
    blocking.sort_by(|a, b| a.as_bytes().cmp(b.as_bytes()));
    blocking.dedup();
    if !blocking.is_empty() && !force {
        return Err(StoreError::format(
            FormatErrorKind::DirtyView,
            format!(
                "view {} has dirty paths on target delta: {}",
                at.display(),
                blocking.join(", ")
            ),
        ));
    }

    let mut next_cache: BTreeMap<String, StatCacheEntry> = old_cache
        .into_iter()
        .filter(|(k, _)| !to_remove.contains(k) && !to_write.contains_key(k))
        .collect();
    let mut stats = ViewStats::default();

    if !marker.writable() {
        unseal_dirs_writable_recursive(at)?;
    }

    let update_res = (|| -> Result<ViewMarker> {
        let mut rem_ordered: Vec<String> = to_remove.into_iter().collect();
        rem_ordered.sort_by(|a, b| a.as_bytes().cmp(b.as_bytes()));
        for rel in rem_ordered {
            if let Some(disk_p) = find_disk_path_for_logical(at, &rel, profile) {
                check_no_untracked_dir_entries(at, &disk_p, &rel, force)?;
                let parent = disk_p.parent().unwrap_or(at).to_path_buf();
                remove_dest(&disk_p)?;
                prune_empty_dirs(at, &parent);
            }
            next_cache.remove(&rel);
        }

        let mut write_keys: Vec<String> = to_write.keys().cloned().collect();
        write_keys.sort_by(|a, b| a.as_bytes().cmp(b.as_bytes()));
        for rel in write_keys {
            let entry = &to_write[&rel];
            let dst = compute_disk_path_for_logical(at, &rel, profile)?;
            check_no_untracked_dir_entries(at, &dst, &rel, force)?;
            if entry.kind().is_file() {
                ensure_safe_parent_dir(at, &dst, force)?;
                remove_dest(&dst)?;
                let is_exec = entry.kind().is_executable();
                let is_chunked = entry.kind().is_chunked();
                let d = entry.digest().expect("blob digest");
                let rung = materialize_blob(
                    engine,
                    d,
                    &dst,
                    is_exec,
                    is_chunked,
                    marker.writable(),
                    false,
                )?;
                let meta = map_io(fs::symlink_metadata(&dst), "lstat", &dst)?;
                stats.entries += 1;
                stats.record_rung(rung);
                next_cache.insert(rel, make_stat_entry(&meta, *d, is_exec, is_chunked));
            } else if entry.kind() == EntryKind::Symlink {
                ensure_safe_parent_dir(at, &dst, force)?;
                remove_dest(&dst)?;
                let target = entry.target().expect("symlink target");
                check_symlink_contained(at, &dst, target)?;
                create_symlink(at, target, &dst)?;
                stats.entries += 1;
                stats.symlinks += 1;
                next_cache.remove(&rel);
            } else if entry.kind() == EntryKind::Conflict {
                let vc = materialize_conflict_entry(
                    engine,
                    at,
                    entry,
                    &dst,
                    marker.writable(),
                    materialize_sides,
                    false,
                    force,
                )?;
                new_conflicts.insert(rel.clone(), vc);
                stats.entries += 1;
                stats.conflicts += 1;
                next_cache.remove(&rel);
            } else {
                if fs::symlink_metadata(&dst).is_ok() {
                    remove_dest(&dst)?;
                }
                stats.parked += 1;
                next_cache.remove(&rel);
            }
        }

        let updated_marker = ViewMarker::new(
            marker.view_id(),
            *target_root,
            *marker.store_id(),
            marker.writable(),
            new_paths,
            new_conflicts,
        )?;
        write_view_marker(at, &updated_marker)?;
        Ok(updated_marker)
    })();

    if !marker.writable() {
        let _ = seal_dirs_readonly_recursive(at);
    }
    let updated_marker = update_res?;
    save_stat_cache(engine, at, next_cache, current_epoch_ns())?;
    Ok((updated_marker, stats))
}

pub(crate) fn resolve_conflict_at(
    engine: &Arc<ObjectEngine>,
    at: &Path,
    rel_path: &str,
    choice: ConflictChoice,
    materialize_sides: bool,
    profile: Profile,
) -> Result<ViewMarker> {
    let marker = read_view_marker(engine, at)?;
    let Some(vc) = marker.conflicts().get(rel_path).cloned() else {
        return Err(StoreError::format(
            FormatErrorKind::InvalidPath,
            format!(
                "path {rel_path:?} is not conflicted in view {}",
                at.display()
            ),
        ));
    };
    let dst = compute_disk_path_for_logical(at, rel_path, profile)?;
    if !marker.writable() {
        unseal_dirs_writable_recursive(at)?;
    }

    let res = (|| -> Result<ViewMarker> {
        if materialize_sides {
            materialize_conflict_sidecars(
                engine,
                at,
                &dst,
                vc.adds(),
                marker.writable(),
                false,
                false,
            )?;
            return Ok(marker.clone());
        }
        let (mut cached, _) = load_stat_cache(engine, at);
        match choice {
            ConflictChoice::Side(idx) => {
                let Some(term) = vc.adds().get(idx) else {
                    return Err(StoreError::format(
                        FormatErrorKind::OutOfRange,
                        format!(
                            "conflict side index {idx} out of range (0..{})",
                            vc.adds().len().saturating_sub(1)
                        ),
                    ));
                };
                materialize_term(engine, at, term, &dst, marker.writable(), profile)?;
                if term.kind().is_file()
                    && let Some(d) = term.digest()
                {
                    let meta = map_io(fs::symlink_metadata(&dst), "lstat", &dst)?;
                    cached.insert(
                        rel_path.to_owned(),
                        make_stat_entry(
                            &meta,
                            *d,
                            term.kind().is_executable(),
                            term.kind().is_chunked(),
                        ),
                    );
                } else {
                    cached.remove(rel_path);
                }
            }
            ConflictChoice::Base => {
                let Some(term) = vc.removes().first() else {
                    return Err(StoreError::format(
                        FormatErrorKind::InvalidFormat,
                        format!("conflict at {rel_path:?} has no base term"),
                    ));
                };
                materialize_term(engine, at, term, &dst, marker.writable(), profile)?;
                if term.kind().is_file()
                    && let Some(d) = term.digest()
                {
                    let meta = map_io(fs::symlink_metadata(&dst), "lstat", &dst)?;
                    cached.insert(
                        rel_path.to_owned(),
                        make_stat_entry(
                            &meta,
                            *d,
                            term.kind().is_executable(),
                            term.kind().is_chunked(),
                        ),
                    );
                } else {
                    cached.remove(rel_path);
                }
            }
            ConflictChoice::Delete => {
                let parent = dst.parent().unwrap_or(at).to_path_buf();
                remove_dest(&dst)?;
                prune_empty_dirs(at, &parent);
                cached.remove(rel_path);
            }
            ConflictChoice::Working => {
                cached.remove(rel_path);
            }
        }

        let mut remaining = marker.conflicts().clone();
        remaining.remove(rel_path);
        let updated_marker = ViewMarker::new(
            marker.view_id(),
            *marker.root(),
            *marker.store_id(),
            marker.writable(),
            marker.paths().to_vec(),
            remaining,
        )?;
        write_view_marker(at, &updated_marker)?;
        sync_view_record_conflicts(engine, &updated_marker)?;
        save_stat_cache(engine, at, cached, current_epoch_ns())?;
        Ok(updated_marker)
    })();

    if !marker.writable() {
        let _ = seal_dirs_readonly_recursive(at);
    }
    res
}

/// Remove materialised view `at` via [`livery_os::remove_sealed_all`] only when its
/// `.strongroom-view` marker matches `expected_view_id`.
pub(crate) fn remove_view_dir(at: &Path, expected_view_id: &str) -> Result<()> {
    let marker_path = at.join(VIEW_MARKER_NAME);
    if !marker_path.is_file() {
        return Err(StoreError::format(
            FormatErrorKind::ViewMissing,
            format!("view {} is missing {VIEW_MARKER_NAME}", at.display()),
        ));
    }
    let marker = ViewMarker::decode(&read_bytes_retry(&marker_path)?)?;
    if marker.view_id() != expected_view_id {
        return Err(StoreError::format(
            FormatErrorKind::ViewMismatch,
            format!(
                "view {} identity mismatch: found {:?}, expected {:?}",
                at.display(),
                marker.view_id(),
                expected_view_id
            ),
        ));
    }
    remove_sealed_all(at)?;
    Ok(())
}

struct CollectWalkCtx<'b, 'a, 'f> {
    batch: &'b mut WriteBatch<'a>,
    at: &'b Path,
    should_unescape: bool,
    profile: Profile,
    allow_names: Option<BTreeSet<&'b str>>,
    exec_set: BTreeSet<String>,
    use_stat_cache: bool,
    cached: BTreeMap<String, StatCacheEntry>,
    synced_at_ns: u64,
    effective_threshold: Option<u64>,
    sparse_paths: Vec<String>,
    unresolved_conflicts: BTreeMap<String, ViewConflict>,
    unresolved_by_dir: BTreeMap<String, BTreeMap<String, ViewConflict>>,
    filter: Option<&'f mut dyn WalkFilter>,
    next_cache: BTreeMap<String, StatCacheEntry>,
    quarantined: Vec<QuarantinedPath>,
}

impl CollectWalkCtx<'_, '_, '_> {
    fn ingest_disk_leaf(
        &mut self,
        disk: &DiskBatchItem,
        rel: &str,
        base_entry: Option<&BaseEntryView<'_>>,
    ) -> Result<Option<TreeEntry>> {
        if disk.kind == DiskEntryKind::Symlink {
            let target_os = map_io(
                fs::read_link(&disk.child_path),
                "read_link",
                &disk.child_path,
            )?;
            let target = path_to_utf8(&target_os, &disk.child_path)?;
            return Ok(Some(TreeEntry::symlink(&disk.logical_name, target)?));
        }
        if !matches!(disk.kind, DiskEntryKind::File | DiskEntryKind::Executable) {
            return Ok(None);
        }

        #[cfg(unix)]
        let cached_exec = false;
        #[cfg(not(unix))]
        let cached_exec = self.cached.get(rel).is_some_and(|prev| prev.executable);

        let is_exec =
            disk.kind == DiskEntryKind::Executable || self.exec_set.contains(rel) || cached_exec;

        let mut preserved_aliases: BTreeMap<String, Vec<u8>> = BTreeMap::new();
        let (digest, size, is_chunked) = if self.use_stat_cache
            && let Some(prev) = self.cached.get(rel)
            && stat_entry_matches(&disk.meta, prev, is_exec, self.synced_at_ns)
            && self.batch.record_and_verify_existing_local(prev.digest)?
        {
            if let Some(be) = base_entry
                && be.digest() == Some(&prev.digest)
                && be.kind().is_chunked() == prev.chunked
            {
                preserved_aliases = be.aliases()?;
            }
            (prev.digest, disk.size, prev.chunked)
        } else {
            let (d, sz, chunked) = self.batch.put_file_with_chunking(
                &disk.child_path,
                disk.size,
                self.effective_threshold,
            )?;
            let raw_d = *d.as_bytes();
            if let Some(be) = base_entry
                && be.digest() == Some(&raw_d)
                && be.kind().is_chunked() == chunked
            {
                preserved_aliases = be.aliases()?;
            }
            (raw_d, sz, chunked)
        };

        self.next_cache.insert(
            rel.to_owned(),
            make_stat_entry(&disk.meta, digest, is_exec, is_chunked),
        );
        let entry_kind = match (is_chunked, is_exec) {
            (false, false) => EntryKind::Blob,
            (false, true) => EntryKind::Executable,
            (true, false) => EntryKind::ChunkedBlob,
            (true, true) => EntryKind::ChunkedExecutable,
        };
        let entry = TreeEntry::new_non_conflict(
            entry_kind,
            disk.logical_name.clone(),
            size,
            Some(digest),
            None,
            0,
            0,
            preserved_aliases,
        )?;
        Ok(Some(entry))
    }

    fn inject_missing_conflicts(
        &self,
        entries: &mut Vec<TreeEntry>,
        rel_prefix: &str,
        seen_names: &BTreeSet<String>,
    ) -> Result<()> {
        if let Some(pending) = self.unresolved_by_dir.get(rel_prefix) {
            for (leaf_name, vc) in pending {
                if !seen_names.contains(leaf_name) {
                    let removes = vc.removes().to_vec();
                    let adds = vc.adds().to_vec();
                    let ce = TreeEntry::conflict(leaf_name, removes, adds)?;
                    entries.push(ce);
                }
            }
        }
        Ok(())
    }

    fn walk_dir(
        &mut self,
        disk_dir: Option<&Path>,
        rel_prefix: &str,
        base_dir: Option<&[u8; DIGEST_SIZE]>,
        tracked_only: bool,
    ) -> Result<(EntryKind, [u8; DIGEST_SIZE], usize)> {
        let entered = if !tracked_only
            && let Some(dir_p) = disk_dir
            && let Some(ref mut f) = self.filter
        {
            f.enter_dir(rel_prefix, dir_p)?;
            true
        } else {
            false
        };

        let res = (|| -> Result<(EntryKind, [u8; DIGEST_SIZE], usize)> {
            let disk_items = match disk_dir {
                Some(dir_p) if is_real_dir(dir_p) => read_sorted_logical_dir(
                    dir_p,
                    dir_p == self.at,
                    self.allow_names.as_ref(),
                    self.should_unescape,
                    self.profile,
                )?,
                _ => Vec::new(),
            };

            let mut base_cursor = {
                let bs = BatchBlockStore::new(self.batch);
                BaseDirCursor::open(&bs, base_dir)?
            };

            let mut di = 0usize;
            let mut entries: Vec<TreeEntry> = Vec::new();
            let mut seen_names: BTreeSet<String> = BTreeSet::new();
            let is_sparse = !self.sparse_paths.is_empty();

            loop {
                let disk_opt = disk_items.get(di);
                let base_opt = base_cursor.peek();
                let cmp = match (disk_opt, &base_opt) {
                    (Some(d), Some(b)) => d.logical_name.as_bytes().cmp(b.name().as_bytes()),
                    (Some(_), None) => std::cmp::Ordering::Less,
                    (None, Some(_)) => std::cmp::Ordering::Greater,
                    (None, None) => break,
                };

                match cmp {
                    std::cmp::Ordering::Greater => {
                        let be = base_opt.expect("base present");
                        let name = be.name().to_owned();
                        let rel = join_rel(rel_prefix, &name);
                        let be_kind = be.kind();
                        let be_sub = be.digest().copied();
                        let be_owned = be.to_tree_entry()?;
                        {
                            let bs = BatchBlockStore::new(self.batch);
                            base_cursor.step(&bs)?;
                        }

                        if let Some(vc) = self.unresolved_conflicts.get(&rel) {
                            seen_names.insert(name.clone());
                            entries.push(TreeEntry::conflict(
                                &name,
                                vc.removes().to_vec(),
                                vc.adds().to_vec(),
                            )?);
                            continue;
                        }

                        if be_kind.is_parked() {
                            if let Some(d) = be_owned.digest() {
                                self.batch.record_root_raw(*d)?;
                            }
                            seen_names.insert(name);
                            entries.push(be_owned);
                        } else if is_sparse {
                            if matches_sparse_target(&rel, &self.sparse_paths) {
                                // Materialised sparse target was deleted on disk.
                            } else if is_dir_kind(be_kind)
                                && is_sparse_ancestor(&rel, &self.sparse_paths)
                            {
                                let (sub_k, sub_d, sub_len) =
                                    self.walk_dir(None, &rel, be_sub.as_ref(), tracked_only)?;
                                if sub_len > 0 {
                                    seen_names.insert(name.clone());
                                    entries.push(TreeEntry::sized(sub_k, &name, 0, sub_d)?);
                                }
                            } else {
                                // Out-of-scope sparse sibling: splice back from base tree!
                                if let Some(d) = be_owned.digest() {
                                    self.batch.record_root_raw(*d)?;
                                }
                                seen_names.insert(name);
                                entries.push(be_owned);
                            }
                        }
                    }
                    std::cmp::Ordering::Less => {
                        let d_item = disk_opt.expect("disk present");
                        di += 1;
                        let name = d_item.logical_name.clone();
                        let rel = join_rel(rel_prefix, &name);

                        if let Some(vc) = self.unresolved_conflicts.get(&rel) {
                            seen_names.insert(name.clone());
                            entries.push(TreeEntry::conflict(
                                &name,
                                vc.removes().to_vec(),
                                vc.adds().to_vec(),
                            )?);
                            continue;
                        }
                        if tracked_only {
                            continue;
                        }
                        if let Some(ref f) = self.filter {
                            match f.classify(&rel, &name, d_item.kind, d_item.size) {
                                FilterDecision::Ignore => continue,
                                FilterDecision::Quarantine { reason } => {
                                    self.quarantined.push(QuarantinedPath { path: rel, reason });
                                    continue;
                                }
                                FilterDecision::Include => {}
                            }
                        }
                        if d_item.kind == DiskEntryKind::Directory {
                            let (sub_k, sub_d, _) =
                                self.walk_dir(Some(&d_item.child_path), &rel, None, false)?;
                            seen_names.insert(name.clone());
                            entries.push(TreeEntry::sized(sub_k, &name, 0, sub_d)?);
                        } else if let Some(item) = self.ingest_disk_leaf(d_item, &rel, None)? {
                            seen_names.insert(name);
                            entries.push(item);
                        }
                    }
                    std::cmp::Ordering::Equal => {
                        let d_item = disk_opt.expect("disk present");
                        di += 1;
                        let be = base_opt.expect("base present");
                        let name = d_item.logical_name.clone();
                        let rel = join_rel(rel_prefix, &name);

                        if let Some(vc) = self.unresolved_conflicts.get(&rel) {
                            {
                                let bs = BatchBlockStore::new(self.batch);
                                base_cursor.step(&bs)?;
                            }
                            seen_names.insert(name.clone());
                            entries.push(TreeEntry::conflict(
                                &name,
                                vc.removes().to_vec(),
                                vc.adds().to_vec(),
                            )?);
                            continue;
                        }

                        if is_dir_kind(be.kind()) {
                            let sub_base = be.digest().copied();
                            {
                                let bs = BatchBlockStore::new(self.batch);
                                base_cursor.step(&bs)?;
                            }
                            if d_item.kind == DiskEntryKind::Directory {
                                let child_tracked_only = if tracked_only {
                                    true
                                } else if let Some(ref f) = self.filter {
                                    !matches!(
                                        f.classify(&rel, &name, DiskEntryKind::Directory, 0),
                                        FilterDecision::Include
                                    )
                                } else {
                                    false
                                };
                                let (sub_k, sub_d, _) = self.walk_dir(
                                    Some(&d_item.child_path),
                                    &rel,
                                    sub_base.as_ref(),
                                    child_tracked_only,
                                )?;
                                seen_names.insert(name.clone());
                                entries.push(TreeEntry::sized(sub_k, &name, 0, sub_d)?);
                            } else if let Some(item) = self.ingest_disk_leaf(d_item, &rel, None)? {
                                seen_names.insert(name);
                                entries.push(item);
                            }
                        } else if d_item.kind == DiskEntryKind::Directory {
                            // Tracked file was replaced on disk by a directory.
                            {
                                let bs = BatchBlockStore::new(self.batch);
                                base_cursor.step(&bs)?;
                            }
                            let (sub_k, sub_d, _) =
                                self.walk_dir(Some(&d_item.child_path), &rel, None, false)?;
                            seen_names.insert(name.clone());
                            entries.push(TreeEntry::sized(sub_k, &name, 0, sub_d)?);
                        } else {
                            // Tracked non-directory entry ALWAYS wins over WalkFilter, and
                            // preserves base aliases unconditionally on a StatCache hit!
                            let ingested = self.ingest_disk_leaf(d_item, &rel, Some(&be))?;
                            {
                                let bs = BatchBlockStore::new(self.batch);
                                base_cursor.step(&bs)?;
                            }
                            if let Some(item) = ingested {
                                seen_names.insert(name);
                                entries.push(item);
                            }
                        }
                    }
                }
            }

            self.inject_missing_conflicts(&mut entries, rel_prefix, &seen_names)?;
            let count = entries.len();
            let mut bs = BatchBlockStore::new(self.batch);
            let (kind, digest) = write_directory(&mut bs, entries, DEFAULT_BOUNDARY_MASK)?;
            Ok((kind, digest, count))
        })();

        if entered && let Some(ref mut f) = self.filter {
            f.leave_dir();
        }
        res
    }
}

pub(crate) fn collect_into_batch(
    batch: &mut WriteBatch<'_>,
    at: &Path,
    opts: &mut CollectOptions<'_>,
) -> Result<CollectedTree> {
    if !at.is_dir() {
        return Err(StoreError::format(
            FormatErrorKind::InvalidPath,
            format!("collect path {} is not a directory", at.display()),
        ));
    }
    let engine = Arc::clone(batch.engine());
    let profile = opts
        .profile
        .or_else(|| engine.manifest().profile())
        .unwrap_or(Profile::Portable);
    let effective_threshold = opts
        .chunk_threshold
        .or_else(|| engine.policy().chunk_threshold());
    if matches!(effective_threshold, Some(0)) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidPolicy,
            "chunk_threshold must be >= 1",
        ));
    }

    let marker_path = at.join(VIEW_MARKER_NAME);
    let marker_exists = marker_path.is_file();
    let should_unescape = match opts.unescape {
        UnescapeMode::Auto => marker_exists,
        UnescapeMode::Always => true,
        UnescapeMode::Never => false,
    };
    let allow_names: Option<BTreeSet<&str>> = opts
        .names
        .as_deref()
        .map(|list| list.iter().map(String::as_str).collect());
    let exec_set: BTreeSet<String> = opts
        .executable
        .iter()
        .map(|p| p.replace('\\', "/").trim_start_matches("./").to_owned())
        .collect();

    let (cached, synced_at_ns) = if opts.use_stat_cache {
        load_stat_cache(&engine, at)
    } else {
        (BTreeMap::new(), 0)
    };

    let mut view_marker: Option<ViewMarker> = None;
    let mut base_root_digest: Option<[u8; DIGEST_SIZE]> = None;
    let mut sparse_paths: Vec<String> = Vec::new();

    if marker_exists
        && let Ok(raw) = read_bytes_retry(&marker_path)
        && let Ok(cand) = ViewMarker::decode(&raw)
        && cand.store_id() == engine.manifest().store_id()
    {
        if batch.has_visible(cand.root()) {
            let _ = batch.record_root_raw(*cand.root());
            base_root_digest = Some(*cand.root());
            if allow_names.is_none() && !cand.paths().is_empty() {
                sparse_paths = cand.paths().to_vec();
            }
        }
        view_marker = Some(cand);
    }

    let mut unresolved_conflicts: BTreeMap<String, ViewConflict> = BTreeMap::new();
    let mut resolved_conflict_paths: BTreeSet<String> = BTreeSet::new();
    if let Some(ref vm) = view_marker {
        for (rel_path, vc) in vm.conflicts() {
            let disk_p = find_disk_path_for_logical(at, rel_path, profile);
            if is_conflict_unresolved(&engine, at, rel_path, vc, disk_p.as_deref())? {
                if !opts.allow_conflicts {
                    return Err(StoreError::format(
                        FormatErrorKind::UnresolvedConflict,
                        format!("unresolved conflict at {rel_path}"),
                    ));
                }
                unresolved_conflicts.insert(rel_path.clone(), vc.clone());
            } else {
                resolved_conflict_paths.insert(rel_path.clone());
            }
        }
    }

    let mut unresolved_by_dir: BTreeMap<String, BTreeMap<String, ViewConflict>> = BTreeMap::new();
    for (rel_path, vc) in &unresolved_conflicts {
        let (parent_rel, leaf_name) = match rel_path.rsplit_once('/') {
            Some((p, l)) => (p.to_owned(), l.to_owned()),
            None => (String::new(), rel_path.clone()),
        };
        unresolved_by_dir
            .entry(parent_rel)
            .or_default()
            .insert(leaf_name, vc.clone());
    }

    let filter_ref: Option<&mut dyn WalkFilter> = match opts.filter {
        Some(ref mut f) => Some(&mut **f),
        None => None,
    };
    let mut ctx = CollectWalkCtx {
        batch,
        at,
        should_unescape,
        profile,
        allow_names,
        exec_set,
        use_stat_cache: opts.use_stat_cache,
        cached,
        synced_at_ns,
        effective_threshold,
        sparse_paths,
        unresolved_conflicts,
        unresolved_by_dir,
        filter: filter_ref,
        next_cache: BTreeMap::new(),
        quarantined: Vec::new(),
    };

    let (entry_kind, root_raw, _) = ctx.walk_dir(Some(at), "", base_root_digest.as_ref(), false)?;

    if !resolved_conflict_paths.is_empty()
        && let Some(ref vm) = view_marker
    {
        let remaining: BTreeMap<String, ViewConflict> = vm
            .conflicts()
            .iter()
            .filter(|(k, _)| !resolved_conflict_paths.contains(*k))
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
        let updated_marker = ViewMarker::new(
            vm.view_id(),
            *vm.root(),
            *vm.store_id(),
            vm.writable(),
            vm.paths().to_vec(),
            remaining,
        )?;
        if !vm.writable() {
            unseal_dirs_writable_recursive(at)?;
        }
        let wres = write_view_marker(at, &updated_marker);
        if !vm.writable() {
            let _ = seal_dirs_readonly_recursive(at);
        }
        wres?;
        sync_view_record_conflicts(&engine, &updated_marker)?;
    }

    if opts.use_stat_cache {
        save_stat_cache(&engine, at, ctx.next_cache, current_epoch_ns())?;
    }
    ctx.quarantined
        .sort_by(|a, b| a.path.as_bytes().cmp(b.path.as_bytes()));
    Ok(CollectedTree {
        digest: engine.wrap_digest(root_raw),
        kind: DirKind::from_entry_kind(entry_kind),
        quarantined: ctx.quarantined,
    })
}
