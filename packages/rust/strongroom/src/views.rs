//! Parallel staged zero-copy materialiser, [`View`] handle, logical-UTF-8-sorted lockstep
//! `TreeRef`/`ProllyNodeRef` base-tree cursor, directory-scoped [`WalkFilter`] with
//! untracked quarantine, racy-clean [`StatCache`] with unconditional alias carry-forward,
//! incremental `View::update`, conflict resolution, and annotation verification
//! (`spec/materialiser.md`).

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::ffi::{OsStr, OsString};
use std::fmt;
use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant, UNIX_EPOCH};

use livery_cbor::Reader;
use livery_os::{
    AtomicDir, AtomicFile, CloneMode, Durability, MadeRung, clone_file, open_readonly_shared,
    read_bytes_retry, remove_sealed_all, replace_atomic, seal_readonly,
};
use sha2::{Digest as _, Sha256};
use unicode_normalization::UnicodeNormalization as _;

use crate::batch::{BatchBlockStore, WriteBatch};
use crate::casefold::casefold_str;
use crate::diff::{is_dir_kind, is_sparse_ancestor, matches_sparse_target, normalize_sparse_paths};
use crate::digest::{DIGEST_SIZE, Digest, compute_digest_bytes, digest_stream, hex_encode};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::{Profile, escape_name, escape_siblings, unescape_name, validate_name};
use crate::fetched_group::{MAX_GROUP_LEN, Wanted, fetch_together};
use crate::fetched_parts::{fetch_missing_parts, fetch_parts_together};
use crate::merge::DirKind;
use crate::objects::{MAX_RECIPE_DEPTH, ObjectEngine, RecipeStream};
use crate::prolly::{
    DEFAULT_BOUNDARY_MASK, ProllyNodeRef, next_validated_prolly_child, next_validated_prolly_leaf,
};
use crate::prolly_map::{
    BlockStore, ReadOnlyBlockStore, is_flat_tree_bytes, iter_directory, write_directory,
};
use crate::recipe::{Recipe, RecipeSegment};
use crate::records::{
    StatCache, StatCacheEntry, ViewConflict, ViewMarker, ViewRecord, ViewSettings,
};
use crate::store::Store;
use crate::tree::{
    ConflictTerm, EntryKind, EntryRef, TreeEntry, TreeRef, next_validated_tree_entry,
};

/// Marker filename written at the root of every materialised view.
pub const VIEW_MARKER_NAME: &str = ".strongroom-view";
/// Legacy Windows `MAX_PATH` threshold (`260`) reported in [`ViewStats::over_limit`].
pub(crate) const WINDOWS_MAX_PATH: usize = 260;

/// Prefix of the directory inside a view where an update stages new files and keeps the
/// replaced ones until it is done. An interrupted update leaves it behind.
const STAGE_PREFIX: &str = ".strongroom-view-stage-";

const COMPARE_CHUNK_BYTES: usize = 65_536;

/// Worker threads that stage the new files of a [`View::update`].
const UPDATE_WORKERS: usize = 4;

/// Longest wait for the clock of a volume to pass the files that were just placed.
const CLOCK_WAIT: Duration = Duration::from_millis(20);

/// Most bytes worth hashing at each check in place of one wait of [`CLOCK_WAIT`].
const CHEAP_TO_HASH: u64 = 16 * 1024 * 1024;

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

/// Deepest directory nesting in a view. The root has depth `0`.
///
/// Trees can nest deeper in the store, but operating systems limit the length of a path, and
/// every level of a walk over a view takes stack.
const MAX_VIEW_DEPTH: usize = 128;

/// Refuse the directory `rel` when it is nested deeper than [`MAX_VIEW_DEPTH`].
fn check_view_depth(rel: &str) -> Result<()> {
    let depth = if rel.is_empty() {
        0
    } else {
        rel.split('/').count()
    };
    if depth > MAX_VIEW_DEPTH {
        return Err(StoreError::format(
            FormatErrorKind::MaxDepth,
            format!("a view cannot nest more than {MAX_VIEW_DEPTH} directories"),
        ));
    }
    Ok(())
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
#[non_exhaustive]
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

/// Diagnostic record for an untracked path that is on disk and that a tree leaves out.
///
/// The cause is [`FilterDecision::Quarantine`], or a name that cannot be stored: one the
/// [`Profile`] forbids, such as `aux.c` or `what?.md` under [`Profile::Portable`], one that is
/// not UTF-8, and in a view also one that is no valid `%XX` escape, such as `100%.txt`, a
/// second spelling of a tracked name, or a name the view keeps for itself.
///
/// [`View::status`] reports both kinds. [`WriteBatch::collect`] fails on a name that cannot be
/// stored, unless [`CollectOptions::skip_unstorable`] is set.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub struct QuarantinedPath {
    /// Logical relative POSIX path within the view or collected directory. When the name has
    /// no logical form, the last component is the name on disk.
    pub path: String,
    /// The reason from [`WalkFilter::classify`], or what is wrong with the name.
    pub reason: String,
}

/// Directory-scoped filter consulted during [`View::status`] and [`WriteBatch::collect`].
///
/// Tracked non-directory entries in the view's base tree always win over filter rules and
/// never invoke [`WalkFilter::classify`].
///
/// An entry whose name no tree can hold is classified under its name on disk.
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
#[non_exhaustive]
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
    /// Relative on-disk paths whose full destination exceeded `260` bytes, the limit
    /// that Windows has by default.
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
#[non_exhaustive]
pub struct ViewStatus {
    /// Sorted logical paths added on disk outside the base tree. A directory is listed when
    /// nothing in it is.
    pub added: Vec<String>,
    /// Sorted logical paths whose on-disk contents, kind, or executable bit changed.
    pub modified: Vec<String>,
    /// Sorted logical paths missing on disk compared to the base tree. A directory is listed
    /// when nothing in it is.
    pub removed: Vec<String>,
    /// Sorted logical paths still carrying unresolved conflict markers.
    pub conflicts: Vec<String>,
    /// Sorted untracked paths that a tree would leave out; see [`QuarantinedPath`]. Those
    /// that no filter quarantined make [`WriteBatch::collect`] fail.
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
#[non_exhaustive]
pub struct CollectedTree {
    /// Staged root directory [`Digest`].
    pub digest: Digest,
    /// Root directory representation (`DirKind::Flat` or `DirKind::Large`).
    pub kind: DirKind,
    /// Sorted untracked paths that are on disk and **not in the tree**: those the filter
    /// quarantined, and with [`CollectOptions::skip_unstorable`] also those whose name cannot be
    /// stored. Check it before deleting the collected directory.
    pub quarantined: Vec<QuarantinedPath>,
}

/// Resolution strategy passed to [`View::resolve_conflict`].
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
#[non_exhaustive]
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
#[non_exhaustive]
pub enum UnescapeMode {
    /// Unescape when the directory is a view that was made under [`Profile::Portable`].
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
    ///
    /// On a file system that cannot clone files, large files of a read-only view are hard
    /// links to the files of the store. Making such a file writable and editing it, or
    /// writing to it as root, damages the store and every view that shares the file.
    /// [`Store::scrub`] finds such damage. Use a writable view for files that may be
    /// edited.
    pub writable: bool,
    /// The profile that decides how names are written to disk and read back (`None` takes
    /// `store.manifest().profile()`). The view keeps it: [`View::status`], [`View::update`]
    /// and [`WriteBatch::collect`] use the same one.
    pub profile: Option<Profile>,
    /// Maximum worker threads used during staged blob placement (`4` by default).
    pub max_workers: usize,
    /// Optional sparse checkout relative path prefixes.
    pub paths: Option<Vec<String>>,
    /// Write the sides of a conflict that has no form on disk of its own, such as one between
    /// binary files, as sidecar files: `<name>.conflict-1`, `<name>.conflict-2` and so on.
    ///
    /// The sidecar files are untracked. A side whose file would have the name of another entry
    /// of the tree is not written. The view keeps this option, so [`View::update`] does the
    /// same.
    pub materialize_sides: bool,
    /// Optional caller-supplied view identifier of 1 to 64 characters of `[A-Za-z0-9_-]`
    /// (`None` generates a random 32-hex ID). An identifier that a view at another path has
    /// is refused, also when the directory of that view is gone.
    ///
    /// A view with the identifier of an earlier view at the same path replaces that view: the
    /// store no longer keeps the objects of the earlier one, wherever its directory is now.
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
}

impl fmt::Debug for StatusOptions<'_> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("StatusOptions")
            .field("has_filter", &self.filter.is_some())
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
    /// The profile that decides how names are read and which ones can be stored.
    ///
    /// `None` takes the profile of the view, or `store.manifest().profile()` for a directory
    /// that is no view. Another profile than the one of the view is refused with
    /// [`FormatErrorKind::ViewMismatch`], because its names would be read wrongly.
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
    /// Leave out files and directories whose name cannot be stored, and report them in
    /// [`CollectedTree::quarantined`], instead of failing with
    /// [`FormatErrorKind::InvalidName`] (`false` by default).
    pub skip_unstorable: bool,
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
            .field("skip_unstorable", &self.skip_unstorable)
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
            skip_unstorable: false,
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
}

impl<'a> View<'a> {
    pub(crate) const fn new(store: &'a Store, record: ViewRecord) -> Self {
        Self { store, record }
    }

    /// Read the marker in the directory of this view.
    ///
    /// Another view, or a view with other settings, can be at the path by now. Nothing that
    /// this handle does is meant for it.
    fn marker(&self) -> Result<ViewMarker> {
        let marker = read_view_marker(self.store.engine(), self.path())?;
        check_same_view(&marker, &self.record)?;
        let _ = read_view_record(self.store.engine(), self.id())?;
        Ok(marker)
    }

    /// Record the state that `marker`, which was just written, gives this view.
    fn save_record(&mut self, marker: &ViewMarker) -> Result<()> {
        let record = ViewRecord::new(
            self.record.id(),
            self.record.at(),
            self.store.engine().wrap_digest(*marker.root()),
            marker.settings().clone(),
            marker.conflicts().clone(),
        )?;
        self.store.save_view_record(&record)?;
        self.record = record;
        Ok(())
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
        let marker = self.marker()?;
        let filter: Option<&mut dyn WalkFilter> = match opts.filter {
            Some(ref mut f) => Some(&mut **f),
            None => None,
        };
        status_at(self.store.engine(), self.path(), &marker, filter)
    }

    /// Incrementally switch this view to `tree` (and optional sparse `paths`), refusing
    /// dirty deltas with [`FormatErrorKind::DirtyView`] unless `force` is `true`.
    ///
    /// A path whose content on disk already equals its entry in `tree` is not dirty. So
    /// updating to the tree that [`WriteBatch::collect`] just returned needs no force.
    ///
    /// An untracked file is dirty when something has to be written in its place: an entry of
    /// `tree`, or a sidecar file ([`ViewOptions::materialize_sides`]).
    ///
    /// With `force`, every path of `tree` ends up as `tree` has it, including paths that are
    /// the same in both trees and were edited or deleted on disk. Untracked entries that are
    /// not in the way stay.
    ///
    /// A failed update leaves the files as they were. Do not run two updates of one view at
    /// the same time.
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
        let _lease = self.store.keep_during_view(*tree.as_bytes())?;
        let (updated_marker, stats) = update_view_at(
            self.store.engine(),
            self.path(),
            &self.marker()?,
            tree.as_bytes(),
            paths,
            force,
        )?;
        self.save_record(&updated_marker)?;
        Ok(stats)
    }

    /// Resolve one conflicted `rel_path` in this view using `choice` and persist the
    /// updated `.strongroom-view` marker and `index/views/<id>.cbor` record.
    pub fn resolve_conflict(&mut self, rel_path: &str, choice: ConflictChoice) -> Result<()> {
        let updated_marker = resolve_conflict_at(
            self.store.engine(),
            self.path(),
            &self.marker()?,
            rel_path,
            choice,
            false,
        )?;
        self.save_record(&updated_marker)
    }

    /// Materialise `.conflict-<N>` sidecar files on demand for conflicted `rel_path`
    /// without clearing the conflict marker.
    ///
    /// Sidecar files that nobody edited are written again.
    ///
    /// # Errors
    ///
    /// Fails with [`FormatErrorKind::DirtyView`], and writes nothing, when another file has the
    /// name of a sidecar file.
    pub fn materialize_conflict_sides(&self, rel_path: &str) -> Result<()> {
        let _ = resolve_conflict_at(
            self.store.engine(),
            self.path(),
            &self.marker()?,
            rel_path,
            ConflictChoice::Working,
            true,
        )?;
        Ok(())
    }

    /// Verify `.strongroom-view` matches `self.id()`, unseal and delete the checkout
    /// directory via [`livery_os::remove_sealed_all`], and delete `index/views/<id>.cbor`.
    ///
    /// Edited and untracked files in the directory are deleted too.
    pub fn remove(self) -> Result<()> {
        let _ = read_view_record(self.store.engine(), self.id())?;
        let at_path = self.path();
        match fs::symlink_metadata(at_path) {
            Ok(_) => remove_view_dir(at_path, self.id())?,
            Err(err) if err.kind() == io::ErrorKind::NotFound => {}
            Err(err) => return Err(StoreError::io("stat_view", at_path, err)),
        }
        self.store
            .engine()
            .tier()
            .remove(&view_record_key(self.id()), None)?;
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

fn mtime_ns(meta: &fs::Metadata) -> i128 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map_or(0, |d| d.as_nanos() as i128)
}

#[cfg(unix)]
fn ctime_ns_and_ino(meta: &fs::Metadata) -> (i128, u64) {
    use std::os::unix::fs::MetadataExt;
    let ctime = i128::from(meta.ctime()) * 1_000_000_000 + i128::from(meta.ctime_nsec());
    (ctime, meta.ino())
}

#[cfg(not(unix))]
fn ctime_ns_and_ino(_meta: &fs::Metadata) -> (i128, u64) {
    (0, 0)
}

pub(crate) fn make_stat_entry(
    meta: &fs::Metadata,
    digest: [u8; DIGEST_SIZE],
    executable: bool,
    chunked: bool,
) -> StatCacheEntry {
    let (ctime_ns, ino) = ctime_ns_and_ino(meta);
    StatCacheEntry {
        size: meta.len(),
        mtime_ns: mtime_ns(meta),
        ctime_ns,
        ino,
        digest,
        executable,
        chunked,
    }
}

/// Return the step in which the file system of a file may round its timestamps down.
///
/// FAT counts in 2 s, HFS+ in 1 s and exFAT in 10 ms. `synced_at_ns` comes from the same
/// volume, but a network drive may round a time only later, when it is read again. Every
/// other file system keeps the time as its clock gave it, and needs no margin.
fn timestamp_step_ns(meta: &fs::Metadata) -> i128 {
    let step = |ns: i128| match ns {
        0 => 0,
        _ if ns % 1_000_000_000 == 0 => 2_000_000_000,
        _ if ns % 10_000_000 == 0 => 10_000_000,
        _ => 0,
    };
    step(mtime_ns(meta)).max(step(ctime_ns_and_ino(meta).0))
}

/// Return whether `meta` proves that the file still has the content `cached` describes.
///
/// A second edit inside one timestamp step leaves every timestamp as it was. So a file proves
/// something only when the clock of its volume had moved on by `synced_at_ns`, because every
/// later edit then gets a later timestamp.
pub(crate) fn stat_entry_matches(
    meta: &fs::Metadata,
    cached: &StatCacheEntry,
    executable: bool,
    synced_at_ns: u64,
) -> bool {
    let mtime = mtime_ns(meta);
    let last_touched = mtime.max(ctime_ns_and_ino(meta).0);
    meta.len() == cached.size
        && executable == cached.executable
        && mtime == cached.mtime_ns
        && last_touched + timestamp_step_ns(meta) < i128::from(synced_at_ns)
        && inode_entry_matches(meta, cached)
}

#[cfg(unix)]
fn same_volume(a: &Path, b: &Path) -> bool {
    use std::os::unix::fs::MetadataExt;
    match (fs::metadata(a), fs::metadata(b)) {
        (Ok(ma), Ok(mb)) => ma.dev() == mb.dev(),
        _ => false,
    }
}

#[cfg(not(unix))]
fn same_volume(a: &Path, b: &Path) -> bool {
    match (fs::canonicalize(a), fs::canonicalize(b)) {
        (Ok(ca), Ok(cb)) => ca.components().next() == cb.components().next(),
        _ => false,
    }
}

/// Return the current time as the file system of the existing directory `dir` stamps it.
///
/// The host clock is no substitute: a file system may round its timestamps down, and a
/// network file system has a clock of its own. The time comes from a file created and
/// removed at once, in the store when it is on the same volume, else beside `dir`, else
/// inside it. Returns `0`, which proves no stat cache entry, when no such file can be made.
fn volume_now_ns(engine: &ObjectEngine, dir: &Path) -> u64 {
    let leaf = format!(".strongroom-clock-{}", engine.random_hex_id(8));
    let store_index = engine.local_tier().map(|tier| tier.root().join("index"));
    for place in [store_index.as_deref(), dir.parent(), Some(dir)]
        .into_iter()
        .flatten()
    {
        if !same_volume(place, dir) {
            continue;
        }
        let probe = place.join(&leaf);
        let Ok(file) = OpenOptions::new().write(true).create_new(true).open(&probe) else {
            continue;
        };
        let stamped = file.metadata().map(|m| mtime_ns(&m));
        drop(file);
        let _ = fs::remove_file(&probe);
        if let Ok(ns) = stamped {
            return u64::try_from(ns).unwrap_or(0);
        }
    }
    0
}

/// Return [`volume_now_ns`] for a tree that nobody else can edit yet, with the files `placed`
/// in it.
///
/// A clock can move in steps of several milliseconds, and a file placed in the current one
/// would be hashed at every check. When such files are large, this waits for the next step.
fn volume_time_after<'e>(
    engine: &ObjectEngine,
    dir: &Path,
    placed: impl Iterator<Item = &'e StatCacheEntry> + Clone,
) -> u64 {
    let started = Instant::now();
    loop {
        let now = volume_now_ns(engine, dir);
        let unproven: u64 = placed
            .clone()
            .filter(|entry| entry.mtime_ns.max(entry.ctime_ns) >= i128::from(now))
            .map(|entry| entry.size)
            .sum();
        if unproven <= CHEAP_TO_HASH || now == 0 || started.elapsed() >= CLOCK_WAIT {
            return now;
        }
        thread::sleep(Duration::from_millis(1));
    }
}

#[cfg(unix)]
fn inode_entry_matches(meta: &fs::Metadata, cached: &StatCacheEntry) -> bool {
    cached.ino == 0 || ctime_ns_and_ino(meta) == (cached.ctime_ns, cached.ino)
}

/// The standard library exposes no inode or change time here, so size and mtime decide.
#[cfg(not(unix))]
fn inode_entry_matches(_meta: &fs::Metadata, _cached: &StatCacheEntry) -> bool {
    true
}

/// Return whether the symlink at `path` has the target `expected`. Windows may hand the
/// target back with `\\` for `/`.
fn link_leads_to(path: &Path, expected: &str) -> bool {
    fs::read_link(path).is_ok_and(|found| {
        found.to_str().is_some_and(|text| {
            if cfg!(windows) {
                text.replace('\\', "/") == expected.replace('\\', "/")
            } else {
                text == expected
            }
        })
    })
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

/// Most symlinks one path may pass through before it is refused as a loop.
const MAX_LINK_HOPS: usize = 40;

/// Refuse the symlink `link_path` when following it leaves `view_root`.
///
/// The target is resolved one component at a time, as the kernel does it: a component that
/// is a symlink on disk is followed before a later `..` applies to where it leads. A
/// component that does not exist counts as a plain directory. Every symlink of the view
/// must already be on disk, because one symlink changes where another one leads.
fn check_symlink_contained(view_root: &Path, link_path: &Path, target: &str) -> Result<()> {
    let refuse = |why: &str| {
        StoreError::format(
            FormatErrorKind::SymlinkEscape,
            format!("symlink {:?} -> {target:?} {why}", link_path.file_name()),
        )
    };
    let link_dir = link_path
        .parent()
        .and_then(|parent| parent.strip_prefix(view_root).ok())
        .ok_or_else(|| refuse("is outside the view root"))?;

    // `None` stands for `..`. The next step is the last element.
    fn push_steps(path: &Path, pending: &mut Vec<Option<OsString>>) -> bool {
        for comp in path.components().rev() {
            match comp {
                Component::CurDir => {}
                Component::ParentDir => pending.push(None),
                Component::Normal(seg) => pending.push(Some(seg.to_owned())),
                Component::RootDir | Component::Prefix(_) => return false,
            }
        }
        true
    }

    let mut at = link_dir.to_path_buf();
    let mut pending = Vec::new();
    if !push_steps(Path::new(target), &mut pending) {
        return Err(refuse("escapes view root"));
    }
    let mut hops = 0usize;
    while let Some(step) = pending.pop() {
        let Some(seg) = step else {
            if !at.pop() {
                return Err(refuse("escapes view root"));
            }
            continue;
        };
        at.push(seg);
        let here = view_root.join(&at);
        if !fs::symlink_metadata(&here).is_ok_and(|m| m.file_type().is_symlink()) {
            continue;
        }
        hops += 1;
        if hops > MAX_LINK_HOPS {
            return Err(refuse("forms a symlink loop"));
        }
        let next = map_io(fs::read_link(&here), "read_link", &here)?;
        at.pop();
        if !push_steps(&next, &mut pending) {
            return Err(refuse("escapes view root"));
        }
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

/// Refuse the recipe or chunk `digest` when its length is not the one that names it says.
///
/// A recipe of a few bytes can describe a file of any length, so this runs before any of it
/// is written.
pub(crate) fn check_recipe_size(
    what: &str,
    digest: &[u8; DIGEST_SIZE],
    actual: u64,
    expected: u64,
) -> Result<()> {
    if actual == expected {
        return Ok(());
    }
    Err(StoreError::format(
        FormatErrorKind::SizeMismatch,
        format!(
            "{what} {} has {actual} bytes, but {expected} are recorded for it",
            hex_encode(digest)
        ),
    ))
}

fn write_recipe_to_file(
    engine: &Arc<ObjectEngine>,
    recipe: &Recipe,
    dst: &Path,
    out: &mut dyn Write,
    depth: usize,
) -> Result<()> {
    if depth > MAX_RECIPE_DEPTH {
        return Err(StoreError::format(
            FormatErrorKind::MaxDepth,
            format!("recipe nests more than {MAX_RECIPE_DEPTH} span levels"),
        ));
    }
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
            RecipeSegment::Chunk { digest, size } => {
                let chunk = engine.get(digest, None)?;
                check_recipe_size("object", digest, chunk.len() as u64, *size)?;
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
            RecipeSegment::Span { digest, span_size } => {
                let sub_raw = engine.get(digest, None)?;
                let sub = Recipe::decode(&sub_raw)?;
                check_recipe_size("recipe", digest, sub.total_size(), *span_size)?;
                write_recipe_to_file(engine, &sub, dst, out, depth + 1)?;
            }
        }
    }
    Ok(())
}

/// Return the length of the file that an entry of `kind` and `size` describes through an
/// `SRR1` recipe, or `None` when its digest names the content itself.
fn chunked_size(kind: EntryKind, size: u64) -> Option<u64> {
    kind.is_chunked().then_some(size)
}

/// Materialise a single raw blob (`chunked_size` is `None`) or the `SRR1` recipe of a file of
/// `chunked_size` bytes at `dst` without routing packed objects through `index/extracted/`.
pub(crate) fn materialize_blob(
    engine: &Arc<ObjectEngine>,
    digest: &[u8; DIGEST_SIZE],
    dst: &Path,
    executable: bool,
    chunked_size: Option<u64>,
    writable: bool,
    direct_in_stage: bool,
) -> Result<MadeRung> {
    ensure_parent_dir(dst)?;

    if let Some(size) = chunked_size {
        let raw = engine.get(digest, None)?;
        let recipe = Recipe::decode(&raw)?;
        check_recipe_size("recipe", digest, recipe.total_size(), size)?;
        fetch_missing_parts(engine, &recipe)?;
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
            write_recipe_to_file(engine, &recipe, dst, &mut file, 0)?;
        } else {
            let mut staged = AtomicFile::new(dst, Durability::Os)?;
            write_recipe_to_file(engine, &recipe, dst, &mut staged, 0)?;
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

/// Return why `name` cannot be an entry at the root of a view, or `None` when it can.
fn reserved_root_name(name: &str) -> Option<&'static str> {
    let folded = casefold_str(name);
    if folded == VIEW_MARKER_NAME {
        Some("the name is reserved for the view marker")
    } else if folded.starts_with(STAGE_PREFIX) {
        Some("the name is reserved for an update that is running or was interrupted")
    } else {
        None
    }
}

/// Refuse to materialise a tree whose root holds a name the view needs for itself.
fn check_root_names(engine: &ObjectEngine, root_digest: &[u8; DIGEST_SIZE]) -> Result<()> {
    for entry in iter_directory(&ReadOnlyBlockStore::new(engine), root_digest)? {
        if let Some(reason) = reserved_root_name(entry.name()) {
            return Err(StoreError::format(
                FormatErrorKind::ReservedName,
                format!("root entry {:?}: {reason}", entry.name()),
            ));
        }
    }
    Ok(())
}

/// Reduce a name to the form under which a file system that ignores case finds it.
fn fold_name(name: &str) -> String {
    casefold_str(&name.nfc().collect::<String>())
}

/// Return whether `dir` finds its existing entry `name` under an upper-case spelling too.
fn ignores_case(dir: &Path, name: &str) -> bool {
    let upper = name.to_ascii_uppercase();
    fs::symlink_metadata(dir.join(&upper)).is_ok()
        && !fs::read_dir(dir)
            .is_ok_and(|rd| rd.flatten().any(|e| e.file_name() == OsStr::new(&upper)))
}

/// Map the names of one tree directory to their names on disk.
///
/// `folds` says that the file system ignores case. The permissive profile stores names as
/// they are, so there two names that differ only by case are refused.
fn disk_names_for(
    names: &[&str],
    profile: Profile,
    folds: bool,
) -> Result<BTreeMap<String, String>> {
    if profile == Profile::Portable {
        return escape_siblings(names);
    }
    if folds {
        let mut seen: HashMap<String, &str> = HashMap::with_capacity(names.len());
        for name in names {
            if let Some(other) = seen.insert(fold_name(name), name) {
                return Err(StoreError::format(
                    FormatErrorKind::DuplicateEntry,
                    format!(
                        "names {other:?} and {name:?} are one file on this file system; \
                         the portable profile keeps them apart"
                    ),
                ));
            }
        }
    }
    Ok(names
        .iter()
        .map(|n| ((*n).to_owned(), (*n).to_owned()))
        .collect())
}

#[cfg(test)]
thread_local! {
    /// Directory listings read by this thread, for tests that count work.
    pub(crate) static DIR_LISTINGS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

fn read_dir_names(disk_dir: &Path) -> Result<Vec<OsString>> {
    #[cfg(test)]
    DIR_LISTINGS.with(|n| n.set(n.get() + 1));
    let mut out = Vec::new();
    for entry_res in map_io(fs::read_dir(disk_dir), "read_dir", disk_dir)? {
        out.push(map_io(entry_res, "read_dir_entry", disk_dir)?.file_name());
    }
    Ok(out)
}

/// How to read the names of a directory on disk.
#[derive(Copy, Clone)]
struct NameRules {
    profile: Profile,
    /// Decode `%XX` escapes (portable profile only).
    unescape: bool,
    /// Fail when two names decode to one logical name, instead of setting one of them apart.
    refuse_duplicates: bool,
}

/// Decode the disk names of one directory. A name that cannot be stored comes back as `Err`
/// with the reason.
///
/// When two names decode to one logical name, the spelling a checkout gives it wins.
fn decode_dir_names(
    disk_names: &[OsString],
    disk_dir: &Path,
    is_root: bool,
    rules: NameRules,
) -> Result<Vec<std::result::Result<String, String>>> {
    let mut out: Vec<std::result::Result<String, String>> = disk_names
        .iter()
        .map(|raw| {
            let text =
                path_to_utf8(Path::new(raw), &disk_dir.join(raw)).map_err(|err| err.to_string())?;
            let logical = decode_entry_name(text, rules.unescape, rules.profile)
                .map_err(|err| err.to_string())?;
            match reserved_root_name(&logical) {
                Some(reason) if is_root => Err(reason.to_owned()),
                _ => Ok(logical),
            }
        })
        .collect();

    let mut by_name: BTreeMap<&str, Vec<usize>> = BTreeMap::new();
    for (idx, name) in out.iter().enumerate() {
        if let Ok(name) = name {
            by_name.entry(name).or_default().push(idx);
        }
    }
    if by_name.values().all(|group| group.len() == 1) {
        return Ok(out);
    }
    let distinct: Vec<&str> = by_name.keys().copied().collect();
    let spelling = escape_siblings(&distinct)?;
    let mut set_apart = Vec::new();
    for (name, group) in &by_name {
        if group.len() == 1 {
            continue;
        }
        if rules.refuse_duplicates {
            return Err(StoreError::format(
                FormatErrorKind::DuplicateEntry,
                format!("duplicate logical name {name:?} in {}", disk_dir.display()),
            ));
        }
        let keep = group
            .iter()
            .copied()
            .find(|&idx| disk_names[idx] == OsStr::new(&spelling[*name]))
            .unwrap_or(group[0]);
        for &idx in group.iter().filter(|&&idx| idx != keep) {
            let reason = format!(
                "the name stands for {name:?}, as {:?} does",
                disk_names[keep]
            );
            set_apart.push((idx, reason));
        }
    }
    for (idx, reason) in set_apart {
        out[idx] = Err(reason);
    }
    Ok(out)
}

/// The entries of one directory on disk.
struct DiskDir {
    /// Logical name to disk name.
    names: BTreeMap<String, OsString>,
    /// Every name in use, in the form the file system compares, with the disk name and the
    /// logical name it stands for, if any.
    taken: HashMap<String, (OsString, Option<String>)>,
}

/// Finds logical paths on disk through one listing per directory.
///
/// The names come from the listing and never from a lookup by path: a file system that
/// ignores case answers a lookup of `foo` with `Foo`.
struct DiskNames<'a> {
    at: &'a Path,
    rules: NameRules,
    /// The file system ignores case.
    folds: bool,
    dirs: HashMap<String, DiskDir>,
}

impl<'a> DiskNames<'a> {
    fn new(at: &'a Path, unescape: bool, profile: Profile) -> Self {
        Self {
            at,
            rules: NameRules {
                profile,
                unescape,
                refuse_duplicates: false,
            },
            folds: ignores_case(at, VIEW_MARKER_NAME),
            dirs: HashMap::new(),
        }
    }

    fn key(&self, disk_name: &OsStr) -> String {
        let text = disk_name.to_string_lossy();
        if self.folds {
            fold_name(&text)
        } else {
            text.into_owned()
        }
    }

    fn load(&mut self, rel_dir: &str, path: &Path) -> Result<()> {
        if self.dirs.contains_key(rel_dir) {
            return Ok(());
        }
        let is_root = rel_dir.is_empty();
        let mut raw = read_dir_names(path)?;
        if is_root {
            raw.retain(|n| n != VIEW_MARKER_NAME);
        }
        let decoded = decode_dir_names(&raw, path, is_root, self.rules)?;
        let mut dir = DiskDir {
            names: BTreeMap::new(),
            taken: HashMap::with_capacity(raw.len()),
        };
        if is_root {
            let marker = OsString::from(VIEW_MARKER_NAME);
            dir.taken.insert(self.key(&marker), (marker, None));
        }
        for (disk, logical) in raw.into_iter().zip(decoded) {
            let logical = logical.ok();
            if let Some(name) = &logical {
                dir.names.insert(name.clone(), disk.clone());
            }
            dir.taken.insert(self.key(&disk), (disk, logical));
        }
        self.dirs.insert(rel_dir.to_owned(), dir);
        Ok(())
    }

    /// Return the path of the logical directory `rel_dir` with its listing loaded, or `None`
    /// when it or a parent is not a real directory.
    fn dir_path(&mut self, rel_dir: &str) -> Result<Option<PathBuf>> {
        let mut path = self.at.to_path_buf();
        let mut logical = String::new();
        self.load("", &path)?;
        for part in rel_dir.split('/').filter(|p| !p.is_empty()) {
            let Some(disk) = self.dirs[&logical].names.get(part) else {
                return Ok(None);
            };
            path.push(disk);
            if !is_real_dir(&path) {
                return Ok(None);
            }
            logical = join_rel(&logical, part);
            self.load(&logical, &path)?;
        }
        Ok(Some(path))
    }

    /// Return where the logical path `rel` is on disk, if it exists.
    fn node(&mut self, rel: &str) -> Result<Option<PathBuf>> {
        let (parent, leaf) = split_rel(rel);
        let Some(mut path) = self.dir_path(parent)? else {
            return Ok(None);
        };
        Ok(self.dirs[parent].names.get(leaf).map(|disk| {
            path.push(disk);
            path
        }))
    }
}

/// Split a logical path into its directory (`""` for the root) and its last name.
fn split_rel(rel: &str) -> (&str, &str) {
    rel.rsplit_once('/').unwrap_or(("", rel))
}

/// Yield the directories above `rel`, nearest first, ending with the root (`""`).
fn parents_of(rel: &str) -> impl Iterator<Item = &str> {
    let first = (!rel.is_empty()).then(|| split_rel(rel).0);
    std::iter::successors(first, |cur| (!cur.is_empty()).then(|| split_rel(cur).0))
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

/// Return the name of the file for side `n` (from 1) of the conflict `leaf`.
fn sidecar_name(leaf: &str, n: usize) -> String {
    format!("{leaf}.conflict-{n}")
}

/// Return the numbers (from 1) of the sides of the conflict `leaf` that get a sidecar file.
///
/// An entry of the tree keeps its name: a side whose file would have the name of one of
/// `siblings`, in any case, gets none.
fn sidecar_sides<'n>(
    leaf: &str,
    adds: &[ConflictTerm],
    siblings: impl Iterator<Item = &'n str>,
) -> Vec<usize> {
    let taken: BTreeSet<String> = siblings.map(fold_name).collect();
    (1..=adds.len())
        .filter(|n| adds[n - 1].kind().is_file())
        .filter(|n| !taken.contains(&fold_name(&sidecar_name(leaf, *n))))
        .collect()
}

/// Write the files of the numbered `sides` of a conflict beside `dst`.
#[allow(clippy::too_many_arguments)]
fn materialize_conflict_sidecars(
    engine: &Arc<ObjectEngine>,
    view_root: &Path,
    dst: &Path,
    adds: &[ConflictTerm],
    sides: &[usize],
    writable: bool,
    direct_in_stage: bool,
    force_replace_parents: bool,
) -> Result<()> {
    ensure_safe_parent_dir(view_root, dst, force_replace_parents)?;
    let leaf_name = dst
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("conflict");
    for &n in sides {
        let term = &adds[n - 1];
        if let Some(d) = term.digest() {
            let sidecar = dst.with_file_name(sidecar_name(leaf_name, n));
            remove_dest(&sidecar)?;
            let _ = materialize_blob(
                engine,
                d,
                &sidecar,
                term.kind().is_executable(),
                chunked_size(term.kind(), term.size()),
                writable,
                direct_in_stage,
            )?;
        }
    }
    Ok(())
}

/// Write the on-disk form of the conflict `entry` at `dst`. When it has none, write the files
/// of the numbered `sides` instead.
///
/// The caller checks where a symlink created here leads.
#[allow(clippy::too_many_arguments)]
fn materialize_conflict_entry(
    engine: &Arc<ObjectEngine>,
    view_root: &Path,
    entry: &TreeEntry,
    dst: &Path,
    writable: bool,
    sides: &[usize],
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
            let chunked = chunked_size(adds[0].kind(), adds[0].size());
            let d = *adds[0].digest().expect("blob digest");
            let _ = materialize_blob(engine, &d, dst, is_exec, chunked, writable, direct_in_stage)?;
            return ViewConflict::new(removes, adds, chunked.is_none().then_some(d));
        }
        let target = adds[0].target().expect("symlink target").to_owned();
        create_symlink(view_root, &target, dst)?;
        return ViewConflict::new(removes, adds, None);
    }

    if fs::symlink_metadata(dst).is_ok() {
        remove_dest(dst)?;
    }
    if !sides.is_empty() {
        materialize_conflict_sidecars(
            engine,
            view_root,
            dst,
            &adds,
            sides,
            writable,
            direct_in_stage,
            force_replace_parents,
        )?;
    }
    ViewConflict::new(removes, adds, None)
}

/// Write the directory `dir_digest` at `dst_dir`, except its symlinks: `links` receives
/// their paths and targets, for the caller to create and check.
/// Write the directory `root` to `dst`, except its symlinks, which are added to `links`.
fn materialize_tree(
    engine: &Arc<ObjectEngine>,
    root: &[u8; DIGEST_SIZE],
    dst: &Path,
    writable: bool,
    profile: Profile,
    folds: bool,
    links: &mut Vec<(PathBuf, String)>,
) -> Result<()> {
    let adapter = ReadOnlyBlockStore::new(engine);
    let mut work = vec![(*root, String::new(), dst.to_path_buf())];
    while let Some((digest, rel, dir)) = work.pop() {
        check_view_depth(&rel)?;
        map_io(fs::create_dir_all(&dir), "create_dir_all", &dir)?;
        let entries = iter_directory(&adapter, &digest)?;
        let names: Vec<&str> = entries.iter().map(TreeEntry::name).collect();
        let mapping = disk_names_for(&names, profile, folds)?;
        for entry in entries {
            let child_dst = dir.join(&mapping[entry.name()]);
            if entry.kind().is_file() {
                let _ = materialize_blob(
                    engine,
                    entry.digest().expect("blob digest"),
                    &child_dst,
                    entry.kind().is_executable(),
                    chunked_size(entry.kind(), entry.size()),
                    writable,
                    false,
                )?;
            } else if is_dir_kind(entry.kind()) {
                let child = *entry.digest().expect("dir digest");
                work.push((child, join_rel(&rel, entry.name()), child_dst));
            } else if entry.kind() == EntryKind::Symlink {
                let target = entry.target().expect("symlink target").to_owned();
                links.push((child_dst, target));
            }
        }
    }
    Ok(())
}

/// One step of a [`ViewEdit`] that can be taken back.
enum Undo {
    Moved { from: PathBuf, to: PathBuf },
    MadeDir(PathBuf),
    MadeLink(PathBuf),
}

/// A set of changes to a view that is either finished or taken back as a whole.
///
/// New files are staged in a directory inside the view, which is on the same volume, and
/// moved into place. What they replace is moved into the same directory and deleted by
/// [`ViewEdit::finish`]. Dropping an unfinished edit moves everything back. When that fails
/// too, the staging directory stays, because it then has the only copy of a file.
struct ViewEdit<'a> {
    disk: DiskNames<'a>,
    /// Replace entries that are in the way, including untracked ones.
    force: bool,
    stage: PathBuf,
    set_aside: usize,
    undo: Vec<Undo>,
    /// A symlink was added, moved or removed, so other symlinks may lead elsewhere.
    links_changed: bool,
    /// Disk names the tree gives to its entries, by directory.
    wanted: HashMap<String, BTreeMap<String, String>>,
    finished: bool,
}

/// An empty place for a new entry, returned by [`ViewEdit::open_slot`].
struct Slot {
    path: PathBuf,
    parent: String,
    leaf: String,
    disk: OsString,
}

/// Return the sidecar files that exist for the conflict staged at `staged`, with the numbers
/// of their sides.
fn staged_sidecars(staged: &Path, sides: usize) -> Vec<(usize, PathBuf)> {
    let leaf = staged.file_name().unwrap_or_default().to_string_lossy();
    (1..=sides)
        .map(|n| (n, staged.with_file_name(sidecar_name(&leaf, n))))
        .filter(|(_, path)| fs::symlink_metadata(path).is_ok())
        .collect()
}

/// Return whether `path` is a file with the content of the conflict side `term`.
fn file_is_side(engine: &Arc<ObjectEngine>, path: &Path, term: &ConflictTerm) -> Result<bool> {
    let Some(digest) = term.digest().filter(|_| term.kind().is_file()) else {
        return Ok(false);
    };
    let meta = map_io(fs::symlink_metadata(path), "lstat", path)?;
    Ok(meta.is_file()
        && meta.len() == term.size()
        && file_has_content(engine, path, digest, term.kind().is_chunked())?)
}

/// Return the error for a view at `at` whose own changes at `paths` an edit would overwrite.
fn dirty_paths(at: &Path, paths: &[String]) -> StoreError {
    StoreError::format(
        FormatErrorKind::DirtyView,
        format!(
            "view {} has dirty paths on target delta: {}",
            at.display(),
            paths.join(", ")
        ),
    )
}

fn move_node(from: &Path, to: &Path) -> Result<()> {
    if fs::symlink_metadata(to).is_ok() {
        return Err(StoreError::format(
            FormatErrorKind::DirtyView,
            format!("{} is in the way", to.display()),
        ));
    }
    replace_atomic(from, to)?;
    Ok(())
}

impl<'a> ViewEdit<'a> {
    fn begin(engine: &ObjectEngine, disk: DiskNames<'a>, force: bool) -> Result<Self> {
        let stage = disk
            .at
            .join(format!("{STAGE_PREFIX}{}", engine.random_hex_id(8)));
        map_io(fs::create_dir(&stage), "create_dir", &stage)?;
        Ok(Self {
            disk,
            force,
            stage,
            set_aside: 0,
            undo: Vec::new(),
            links_changed: false,
            wanted: HashMap::new(),
            finished: false,
        })
    }

    fn finish(mut self) {
        self.finished = true;
        let _ = remove_sealed_all(&self.stage);
    }

    fn in_the_way(&self, path: &Path) -> StoreError {
        StoreError::format(
            FormatErrorKind::DirtyView,
            format!(
                "view {} has {} in the way of the update",
                self.disk.at.display(),
                path.display()
            ),
        )
    }

    /// Record that `disk` in the listed directory `parent` now has the name `leaf`.
    fn list_name(&mut self, parent: &str, leaf: &str, disk: &OsStr) {
        let key = self.disk.key(disk);
        let dir = self.disk.dirs.get_mut(parent).expect("listed directory");
        dir.names.insert(leaf.to_owned(), disk.to_owned());
        dir.taken
            .insert(key, (disk.to_owned(), Some(leaf.to_owned())));
    }

    fn unlist_name(&mut self, parent: &str, disk: &OsStr) {
        let key = self.disk.key(disk);
        let dir = self.disk.dirs.get_mut(parent).expect("listed directory");
        if let Some((_, Some(leaf))) = dir.taken.remove(&key) {
            dir.names.remove(&leaf);
            let rel = join_rel(parent, &leaf);
            let below = format!("{rel}/");
            self.disk
                .dirs
                .retain(|dir, _| *dir != rel && !dir.starts_with(&below));
        }
    }

    /// Move the entry `disk` of the listed directory `parent` into the staging directory.
    fn take_away(&mut self, parent: &str, parent_path: &Path, disk: &OsStr) -> Result<()> {
        let from = parent_path.join(disk);
        if fs::symlink_metadata(&from).is_ok_and(|m| m.file_type().is_symlink()) {
            self.links_changed = true;
        }
        let to = self.stage.join(format!("old-{}", self.set_aside));
        self.set_aside += 1;
        move_node(&from, &to)?;
        self.undo.push(Undo::Moved { from, to });
        self.unlist_name(parent, disk);
        Ok(())
    }

    /// Move the logical path `rel` out of the view, if it exists.
    fn remove(&mut self, rel: &str) -> Result<()> {
        let Some(path) = self.disk.node(rel)? else {
            return Ok(());
        };
        if !self.force && is_real_dir(&path) {
            return Err(self.in_the_way(&path));
        }
        self.remove_node(rel, &path)
    }

    fn remove_node(&mut self, rel: &str, path: &Path) -> Result<()> {
        let parent_path = path.parent().expect("view entry has a parent directory");
        let disk = path.file_name().expect("view entry has a name");
        self.take_away(split_rel(rel).0, parent_path, disk)
    }

    /// Remove the directory `rel` if it exists and is empty. Returns whether it is gone.
    fn remove_empty_dir(&mut self, rel: &str) -> Result<bool> {
        let Some(path) = self.disk.dir_path(rel)? else {
            return Ok(true);
        };
        if !read_dir_names(&path)?.is_empty() {
            return Ok(false);
        }
        self.remove_node(rel, &path)?;
        Ok(true)
    }

    /// Pick the disk name for the new entry `leaf` of the listed directory `parent`.
    ///
    /// Without force, an untracked entry whose name differs only by case is never touched.
    fn free_name(&mut self, parent: &str, parent_path: &Path, leaf: &str) -> Result<OsString> {
        let portable = self.disk.rules.profile == Profile::Portable;
        let plain = match self.wanted.get(parent).and_then(|names| names.get(leaf)) {
            Some(disk) => disk.clone(),
            None if portable => escape_name(leaf, false)?,
            None => leaf.to_owned(),
        };
        let taken = &self.disk.dirs[parent].taken;
        let Some((occupant, occupant_name)) = taken.get(&self.disk.key(OsStr::new(&plain))) else {
            return Ok(plain.into());
        };
        if portable {
            let escaped = escape_name(leaf, true)?;
            if !taken.contains_key(&self.disk.key(OsStr::new(&escaped))) {
                return Ok(escaped.into());
            }
        }
        let occupant = occupant.clone();
        let occupant_path = parent_path.join(&occupant);
        if !self.force || occupant == VIEW_MARKER_NAME {
            return Err(self.in_the_way(&occupant_path));
        }
        if portable && let Some(name) = occupant_name.clone() {
            let other = escape_name(&name, true)?;
            if !taken.contains_key(&self.disk.key(OsStr::new(&other))) {
                self.rename(parent, parent_path, &name, &occupant, &other)?;
                return Ok(plain.into());
            }
        }
        self.take_away(parent, parent_path, &occupant)?;
        Ok(plain.into())
    }

    fn rename(
        &mut self,
        parent: &str,
        parent_path: &Path,
        leaf: &str,
        disk: &OsStr,
        new_disk: &str,
    ) -> Result<()> {
        let from = parent_path.join(disk);
        let to = parent_path.join(new_disk);
        move_node(&from, &to)?;
        self.undo.push(Undo::Moved { from, to });
        self.links_changed = true;
        let old_key = self.disk.key(disk);
        let dir = self.disk.dirs.get_mut(parent).expect("listed directory");
        dir.taken.remove(&old_key);
        self.list_name(parent, leaf, OsStr::new(new_disk));
        Ok(())
    }

    /// Give the entries of the tree directory `rel_dir` that are on disk the names `wanted`
    /// has for them, so that names which differ only by case do not meet.
    fn settle_names(&mut self, rel_dir: &str, wanted: BTreeMap<String, String>) -> Result<()> {
        let mut renames = Vec::new();
        let path = self.disk.dir_path(rel_dir)?;
        if path.is_some() {
            let names = &self.disk.dirs[rel_dir].names;
            for (leaf, want) in &wanted {
                if let Some(disk) = names.get(leaf)
                    && disk != OsStr::new(want)
                {
                    renames.push((leaf.clone(), disk.clone(), want.clone()));
                }
            }
        }
        self.wanted.insert(rel_dir.to_owned(), wanted);
        let Some(path) = path else {
            return Ok(());
        };
        for (leaf, disk, want) in renames {
            let taken = &self.disk.dirs[rel_dir].taken;
            let mut new_disk = OsString::from(want);
            if taken.contains_key(&self.disk.key(&new_disk)) {
                if disk == OsStr::new(&escape_name(&leaf, true)?) {
                    // An untracked entry has the plain name, and this one clashes with nothing.
                    continue;
                }
                new_disk = self.free_name(rel_dir, &path, &leaf)?;
            }
            let new_disk = new_disk.to_string_lossy();
            self.rename(rel_dir, &path, &leaf, &disk, &new_disk)?;
        }
        Ok(())
    }

    /// Return the path of the real directory `rel_dir`, creating it and its parents.
    fn ensure_dir(&mut self, rel_dir: &str) -> Result<PathBuf> {
        let mut path = self.disk.at.to_path_buf();
        let mut logical = String::new();
        self.disk.load("", &path)?;
        for part in rel_dir.split('/').filter(|p| !p.is_empty()) {
            let existing = self.disk.dirs[&logical].names.get(part).cloned();
            let mut found = None;
            if let Some(disk) = existing {
                let next = path.join(&disk);
                if is_real_dir(&next) {
                    found = Some(next);
                } else if self.force {
                    self.take_away(&logical, &path, &disk)?;
                } else {
                    return Err(StoreError::format(
                        FormatErrorKind::SymlinkEscape,
                        format!(
                            "intermediate component {} in view {} is not a real directory",
                            next.display(),
                            self.disk.at.display()
                        ),
                    ));
                }
            }
            path = match found {
                Some(next) => next,
                None => {
                    let disk = self.free_name(&logical, &path, part)?;
                    let next = path.join(&disk);
                    map_io(fs::create_dir(&next), "create_dir", &next)?;
                    self.undo.push(Undo::MadeDir(next.clone()));
                    self.list_name(&logical, part, &disk);
                    next
                }
            };
            logical = join_rel(&logical, part);
            self.disk.load(&logical, &path)?;
        }
        Ok(path)
    }

    /// Make room for a new entry at `rel`. An entry already there is moved away when
    /// `replace` or force allows it, a directory also when it is empty.
    fn open_slot(&mut self, rel: &str, replace: bool, replace_dir: bool) -> Result<Slot> {
        let (parent, leaf) = split_rel(rel);
        let parent_path = self.ensure_dir(parent)?;
        if let Some(disk) = self.disk.dirs[parent].names.get(leaf).cloned() {
            let path = parent_path.join(&disk);
            let allowed = if is_real_dir(&path) {
                replace_dir || read_dir_names(&path)?.is_empty()
            } else {
                replace
            };
            if !self.force && !allowed {
                return Err(self.in_the_way(&path));
            }
            self.take_away(parent, &parent_path, &disk)?;
        }
        let disk = self.free_name(parent, &parent_path, leaf)?;
        Ok(Slot {
            path: parent_path.join(&disk),
            parent: parent.to_owned(),
            leaf: leaf.to_owned(),
            disk,
        })
    }

    /// Move the staged file or directory `staged` into `slot`.
    fn fill(&mut self, slot: Slot, staged: PathBuf) -> Result<PathBuf> {
        move_node(&staged, &slot.path)?;
        self.undo.push(Undo::Moved {
            from: staged,
            to: slot.path.clone(),
        });
        self.list_name(&slot.parent, &slot.leaf, &slot.disk);
        Ok(slot.path)
    }

    fn make_link(&mut self, path: &Path, target: &str) -> Result<()> {
        create_symlink(self.disk.at, target, path)?;
        self.undo.push(Undo::MadeLink(path.to_path_buf()));
        self.links_changed = true;
        Ok(())
    }

    fn fill_link(&mut self, slot: &Slot, target: &str) -> Result<()> {
        self.make_link(&slot.path, target)?;
        self.list_name(&slot.parent, &slot.leaf, &slot.disk);
        Ok(())
    }

    /// Return the paths beside the conflict `rel` where one of its staged sidecar files has to
    /// go and the user has something of their own.
    ///
    /// A file with the content of the side itself is not the user's: an earlier edit wrote it.
    fn occupied_sidecars(
        &mut self,
        engine: &Arc<ObjectEngine>,
        rel: &str,
        staged: &Path,
        adds: &[ConflictTerm],
    ) -> Result<Vec<String>> {
        let mut occupied = Vec::new();
        for (n, _) in staged_sidecars(staged, adds.len()) {
            let side = sidecar_name(rel, n);
            let Some(path) = self.disk.node(&side)? else {
                continue;
            };
            if is_real_dir(&path) && read_dir_names(&path)?.is_empty() {
                // Replacing an empty directory loses nothing.
                continue;
            }
            if !file_is_side(engine, &path, &adds[n - 1])? {
                occupied.push(side);
            }
        }
        Ok(occupied)
    }

    /// Move the staged sidecar files beside the conflicted path `rel`.
    ///
    /// They replace what is there, so without force [`ViewEdit::occupied_sidecars`] comes
    /// first.
    fn place_sidecars(&mut self, rel: &str, staged: &Path, sides: usize) -> Result<()> {
        for (n, sidecar) in staged_sidecars(staged, sides) {
            let slot = self.open_slot(&sidecar_name(rel, n), true, false)?;
            self.fill(slot, sidecar)?;
        }
        Ok(())
    }

    /// Refuse the edit when a symlink of the tree `root` leads out of the view.
    ///
    /// Every symlink is checked, because a changed symlink can redirect an unchanged one.
    /// A symlink on disk that is not the tree's own is the user's and is left alone.
    fn check_tree_links(
        &mut self,
        engine: &ObjectEngine,
        root: &[u8; DIGEST_SIZE],
        norm_paths: &[String],
    ) -> Result<()> {
        if !self.links_changed {
            return Ok(());
        }
        for (rel, entry) in flatten_expected(engine, root, norm_paths)? {
            let targets: Vec<&str> = if entry.kind() == EntryKind::Conflict {
                let terms = entry.removes().iter().chain(entry.adds());
                terms.filter_map(ConflictTerm::target).collect()
            } else {
                entry.target().into_iter().collect()
            };
            if targets.is_empty() {
                continue;
            }
            let Some(path) = self.disk.node(&rel)? else {
                continue;
            };
            if let Some(target) = targets.iter().find(|t| link_leads_to(&path, t)) {
                check_symlink_contained(self.disk.at, &path, target)?;
            }
        }
        Ok(())
    }
}

impl Drop for ViewEdit<'_> {
    fn drop(&mut self) {
        if self.finished {
            return;
        }
        let mut restored = true;
        while let Some(step) = self.undo.pop() {
            restored &= match step {
                Undo::Moved { from, to } => move_node(&to, &from).is_ok(),
                Undo::MadeDir(path) => fs::remove_dir(&path).is_ok(),
                Undo::MadeLink(path) => remove_sealed_all(&path).is_ok(),
            };
        }
        if restored {
            let _ = remove_sealed_all(&self.stage);
        }
    }
}

/// Replace the conflicted path `rel` with one side of the conflict. Returns where a file
/// landed, or `None` for any other kind.
fn place_term(
    engine: &Arc<ObjectEngine>,
    edit: &mut ViewEdit<'_>,
    rel: &str,
    term: &ConflictTerm,
    writable: bool,
) -> Result<Option<PathBuf>> {
    let staged = edit.stage.join("term");
    if term.kind().is_file() {
        let _ = materialize_blob(
            engine,
            term.digest().expect("blob digest"),
            &staged,
            term.kind().is_executable(),
            chunked_size(term.kind(), term.size()),
            writable,
            true,
        )?;
        let slot = edit.open_slot(rel, true, true)?;
        return Ok(Some(edit.fill(slot, staged)?));
    }
    if is_dir_kind(term.kind()) {
        let mut links = Vec::new();
        materialize_tree(
            engine,
            term.digest().expect("dir digest"),
            &staged,
            writable,
            edit.disk.rules.profile,
            edit.disk.folds,
            &mut links,
        )?;
        let slot = edit.open_slot(rel, true, true)?;
        let placed = edit.fill(slot, staged.clone())?;
        let mut made = Vec::with_capacity(links.len());
        for (link, target) in links {
            let below = link.strip_prefix(&staged).expect("staged link path");
            let link = placed.join(below);
            edit.make_link(&link, &target)?;
            made.push((link, target));
        }
        for (link, target) in &made {
            check_symlink_contained(edit.disk.at, link, target)?;
        }
        return Ok(None);
    }
    let slot = edit.open_slot(rel, true, true)?;
    if let Some(target) = term.target() {
        edit.fill_link(&slot, target)?;
    }
    Ok(None)
}

fn is_conflict_unresolved(
    engine: &ObjectEngine,
    vc: &ViewConflict,
    disk_path: Option<&Path>,
) -> Result<bool> {
    let found = disk_path.and_then(|p| Some((p, fs::symlink_metadata(p).ok()?)));
    let Some((p, meta)) = found else {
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

/// Return whether `at` has a marker that is a regular file. A symlink is no marker, so
/// nothing outside the view is ever read as one.
pub(crate) fn has_view_marker(at: &Path) -> bool {
    fs::symlink_metadata(at.join(VIEW_MARKER_NAME)).is_ok_and(|m| m.is_file())
}

pub(crate) fn read_view_marker(engine: &ObjectEngine, at: &Path) -> Result<ViewMarker> {
    let marker_path = at.join(VIEW_MARKER_NAME);
    if !has_view_marker(at) {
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

/// Refuse a marker and a record that do not describe the same view.
///
/// Only an update changes the tree, the paths and the conflicts, and it writes them to the
/// marker first. All the rest stays as the view was made.
pub(crate) fn check_same_view(marker: &ViewMarker, record: &ViewRecord) -> Result<()> {
    let (found, recorded) = (marker.settings(), record.settings());
    let differs = if marker.view_id() != record.id() {
        format!("is view {:?}", marker.view_id())
    } else if found.profile != recorded.profile {
        format!(
            "has the profile {}, not {}",
            found.profile, recorded.profile
        )
    } else if found.writable != recorded.writable {
        format!("has writable = {}", found.writable)
    } else if found.materialize_sides != recorded.materialize_sides {
        format!("has materialize_sides = {}", found.materialize_sides)
    } else {
        return Ok(());
    };
    Err(StoreError::format(
        FormatErrorKind::ViewMismatch,
        format!(
            "{} is not the recorded view {:?}: its marker {differs}",
            record.at(),
            record.id()
        ),
    ))
}

/// Read the record of view `id`, if it has one.
///
/// A damaged record counts as none, because every writer of a view writes a new one from the
/// marker. A record with a key that this version has to know and does not is an error: to
/// write it again would lose the key.
fn read_view_record(engine: &ObjectEngine, id: &str) -> Result<Option<ViewRecord>> {
    let Some(raw) = engine.tier_get_optional(&view_record_key(id))? else {
        return Ok(None);
    };
    match ViewRecord::decode(&raw, engine.manifest().algorithm()) {
        Ok(record) => Ok(Some(record)),
        Err(err) if err.code() == "invalid_key" => Err(err),
        Err(_) => Ok(None),
    }
}

/// Return the storage key of the record of view `id`.
pub(crate) fn view_record_key(id: &str) -> String {
    format!("index/views/{id}.cbor")
}

fn sync_view_record_conflicts(engine: &ObjectEngine, marker: &ViewMarker) -> Result<()> {
    let Some(old) = read_view_record(engine, marker.view_id())? else {
        return Ok(());
    };
    let updated = ViewRecord::new(
        old.id(),
        old.at(),
        old.tree(),
        old.settings().clone(),
        marker.conflicts().clone(),
    )?;
    engine.tier().put(
        &view_record_key(marker.view_id()),
        &updated.encode(),
        false,
        None,
    )?;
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
    let stream = RecipeStream::new(*expected_digest, recipe);
    let mut file = open_readonly_shared(file_path)?;
    let mut a = vec![0u8; COMPARE_CHUNK_BYTES];
    let mut b = vec![0u8; COMPARE_CHUNK_BYTES];
    let mut offset = 0u64;
    loop {
        let na = engine.read_recipe_stream(&stream, offset, &mut a)?;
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
    /// The logical name, or the disk name when that cannot be stored.
    logical_name: String,
    child_path: PathBuf,
    meta: fs::Metadata,
    kind: DiskEntryKind,
    size: u64,
}

/// One directory on disk as the status and collect walks read it.
struct DiskBatch {
    /// Entries with a logical name, sorted by its UTF-8 bytes.
    items: Vec<DiskBatchItem>,
    /// Entries whose name cannot be stored, with the reason, sorted the same way.
    odd: Vec<(DiskBatchItem, String)>,
}

/// Read `disk_dir`, unescape filenames to logical UTF-8 names, and classify
/// `DiskEntryKind` from `symlink_metadata`.
fn read_sorted_logical_dir(
    disk_dir: &Path,
    is_root: bool,
    allow_names: Option<&BTreeSet<&str>>,
    rules: NameRules,
) -> Result<DiskBatch> {
    let mut names = read_dir_names(disk_dir)?;
    if is_root {
        names.retain(|name| {
            name != VIEW_MARKER_NAME
                && allow_names
                    .is_none_or(|allow| name.to_str().is_some_and(|text| allow.contains(text)))
        });
    }
    let decoded = decode_dir_names(&names, disk_dir, is_root, rules)?;
    let mut batch = DiskBatch {
        items: Vec::with_capacity(names.len()),
        odd: Vec::new(),
    };
    for (disk_name, logical) in names.into_iter().zip(decoded) {
        let child_path = disk_dir.join(&disk_name);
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
        let (logical_name, reason) = match logical {
            Ok(name) => (name, None),
            Err(reason) => (disk_name.to_string_lossy().into_owned(), Some(reason)),
        };
        let item = DiskBatchItem {
            logical_name,
            child_path,
            meta,
            kind,
            size,
        };
        match reason {
            None => batch.items.push(item),
            Some(reason) => batch.odd.push((item, reason)),
        }
    }
    batch
        .items
        .sort_by(|a, b| a.logical_name.as_bytes().cmp(b.logical_name.as_bytes()));
    batch
        .odd
        .sort_by(|(a, _), (b, _)| a.logical_name.as_bytes().cmp(b.logical_name.as_bytes()));
    Ok(batch)
}

/// Report the untracked entries of `rel_prefix` whose name cannot be stored: in `quarantined`
/// when the filter says so, else in `unstorable`.
///
/// The filter sees the disk name first, so an ignored entry is not reported.
fn report_odd_names(
    odd: Vec<(DiskBatchItem, String)>,
    rel_prefix: &str,
    filter: Option<&dyn WalkFilter>,
    quarantined: &mut Vec<QuarantinedPath>,
    unstorable: &mut Vec<QuarantinedPath>,
) {
    for (item, reason) in odd {
        if item.kind == DiskEntryKind::Other {
            continue;
        }
        let path = join_rel(rel_prefix, &item.logical_name);
        let decision = filter.map_or(FilterDecision::Include, |f| {
            f.classify(&path, &item.logical_name, item.kind, item.size)
        });
        match decision {
            FilterDecision::Ignore => {}
            FilterDecision::Quarantine { reason } => {
                quarantined.push(QuarantinedPath { path, reason });
            }
            FilterDecision::Include => unstorable.push(QuarantinedPath { path, reason }),
        }
    }
}

/// Most paths that one error message lists.
const MAX_LISTED_PATHS: usize = 20;

/// Return the error for a directory `at` with `paths` whose names cannot be stored.
fn unstorable_names(at: &Path, paths: &[QuarantinedPath], profile: Profile) -> StoreError {
    let mut listed: Vec<String> = paths
        .iter()
        .take(MAX_LISTED_PATHS)
        .map(|p| format!("{:?} ({})", p.path, p.reason))
        .collect();
    if paths.len() > MAX_LISTED_PATHS {
        listed.push(format!("and {} more", paths.len() - MAX_LISTED_PATHS));
    }
    StoreError::format(
        FormatErrorKind::InvalidName,
        format!(
            "{} has names that cannot be stored under the {profile} profile: {}; rename them, \
             ignore them with a filter, or set CollectOptions::skip_unstorable to leave them out",
            at.display(),
            listed.join(", ")
        ),
    )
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
    /// Receives a fresh stat entry for every tracked file found unchanged.
    verified: Option<&'a mut BTreeMap<String, StatCacheEntry>>,
    added: Vec<String>,
    modified: Vec<String>,
    removed: Vec<String>,
    conflicts: Vec<String>,
    quarantined: Vec<QuarantinedPath>,
    unstorable: Vec<QuarantinedPath>,
}

impl StatusWalkCtx<'_, '_> {
    /// Record the tracked directory `rel` as gone: its files, or the directory itself when
    /// nothing in it is recorded.
    fn record_removed_base_dir(&mut self, dir_digest: &[u8; DIGEST_SIZE], rel: &str) -> Result<()> {
        let before = self.removed.len() + self.conflicts.len();
        self.record_removed_base_subtree(dir_digest, rel)?;
        if self.removed.len() + self.conflicts.len() == before
            && scope_of(rel, self.norm_paths) == Scope::Inside
        {
            self.removed.push(rel.to_owned());
        }
        Ok(())
    }

    fn record_removed_base_subtree(
        &mut self,
        dir_digest: &[u8; DIGEST_SIZE],
        prefix: &str,
    ) -> Result<()> {
        check_view_depth(prefix)?;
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
                if is_conflict_unresolved(self.engine, vc, None)? {
                    self.conflicts.push(rel);
                } else {
                    self.removed.push(rel);
                }
            } else if is_dir_kind(kind) {
                let sd = sub_d.expect("directory entry carries digest");
                self.record_removed_base_dir(&sd, &rel)?;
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
            let link_ok = base
                .target()
                .is_some_and(|t| link_leads_to(&disk.child_path, t));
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
        let known = self.cached.get(rel).filter(|prev| {
            prev.chunked == base_chunked
                && stat_entry_matches(&disk.meta, prev, is_exec, self.synced_at_ns)
                && &prev.digest == exp_digest
        });
        if known.is_none()
            && !file_has_content(self.engine, &disk.child_path, exp_digest, base_chunked)?
        {
            self.modified.push(rel.to_owned());
            return Ok(());
        }
        if let Some(verified) = &mut self.verified {
            verified.insert(
                rel.to_owned(),
                make_stat_entry(&disk.meta, *exp_digest, base_exec, base_chunked),
            );
        }
        Ok(())
    }

    fn walk_dir(
        &mut self,
        disk_dir: &Path,
        rel_prefix: &str,
        base_dir: Option<&[u8; DIGEST_SIZE]>,
        tracked_only: bool,
    ) -> Result<()> {
        check_view_depth(rel_prefix)?;
        let entered = if !tracked_only && let Some(ref mut f) = self.filter {
            f.enter_dir(rel_prefix, disk_dir)?;
            true
        } else {
            false
        };

        let res = (|| -> Result<()> {
            let batch = read_sorted_logical_dir(
                disk_dir,
                disk_dir == self.at,
                None,
                NameRules {
                    profile: self.profile,
                    unescape: self.profile == Profile::Portable,
                    refuse_duplicates: false,
                },
            )?;
            if !tracked_only {
                report_odd_names(
                    batch.odd,
                    rel_prefix,
                    self.filter.as_deref(),
                    &mut self.quarantined,
                    &mut self.unstorable,
                );
            }
            let disk_items = batch.items;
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
                            if is_conflict_unresolved(self.engine, vc, None)? {
                                self.conflicts.push(rel);
                            } else {
                                self.removed.push(rel);
                            }
                        } else if is_dir_kind(kind) {
                            let sd = sub_d.expect("directory entry carries digest");
                            self.record_removed_base_dir(&sd, &rel)?;
                        } else if is_materialisable_leaf_kind(kind) {
                            self.removed.push(rel);
                        }
                    }
                    std::cmp::Ordering::Less => {
                        let d_item = disk_opt.expect("disk present");
                        di += 1;
                        let rel = join_rel(rel_prefix, &d_item.logical_name);

                        if let Some(vc) = self.marker_conflicts.get(&rel) {
                            if is_conflict_unresolved(self.engine, vc, Some(&d_item.child_path))? {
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
                            let before = self.added.len();
                            self.walk_dir(&d_item.child_path, &rel, None, false)?;
                            if self.added.len() == before {
                                // Collect keeps the directory, so it is a change of its own.
                                self.added.push(rel);
                            }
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
                            if is_conflict_unresolved(self.engine, vc, Some(&d_item.child_path))? {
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
                                self.record_removed_base_dir(&sd, &rel)?;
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
    marker: &ViewMarker,
    filter: Option<&mut dyn WalkFilter>,
) -> Result<ViewStatus> {
    walk_status(engine, at, marker, filter, None)
}

/// Compare the view at `at` with the tree its `marker` names. `verified` receives a fresh
/// stat entry for every tracked file found unchanged.
fn walk_status(
    engine: &Arc<ObjectEngine>,
    at: &Path,
    marker: &ViewMarker,
    filter: Option<&mut dyn WalkFilter>,
    verified: Option<&mut BTreeMap<String, StatCacheEntry>>,
) -> Result<ViewStatus> {
    let (cached, synced_at_ns) = load_stat_cache(engine, at);
    let mut ctx = StatusWalkCtx {
        engine,
        blocks: ReadOnlyBlockStore::new(engine),
        at,
        profile: marker.profile(),
        norm_paths: marker.paths(),
        marker_conflicts: marker.conflicts(),
        cached: &cached,
        synced_at_ns,
        filter,
        verified,
        added: Vec::new(),
        modified: Vec::new(),
        removed: Vec::new(),
        conflicts: Vec::new(),
        quarantined: Vec::new(),
        unstorable: Vec::new(),
    };
    ctx.walk_dir(at, "", Some(marker.root()), false)?;
    ctx.quarantined.append(&mut ctx.unstorable);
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
    /// See [`chunked_size`].
    chunked_size: Option<u64>,
}

impl BlobTask {
    fn is_chunked(&self) -> bool {
        self.chunked_size.is_some()
    }

    fn place(
        &self,
        engine: &Arc<ObjectEngine>,
        writable: bool,
    ) -> Result<(MadeRung, StatCacheEntry)> {
        let rung = materialize_blob(
            engine,
            &self.digest,
            &self.dst,
            self.executable,
            self.chunked_size,
            writable,
            true,
        )?;
        let meta = map_io(fs::symlink_metadata(&self.dst), "lstat", &self.dst)?;
        let stat = make_stat_entry(&meta, self.digest, self.executable, self.is_chunked());
        Ok((rung, stat))
    }
}

/// Fetch what the files of `tasks` need and this store does not have, in few requests.
fn fetch_for_blobs(engine: &ObjectEngine, tasks: &[BlobTask], max_workers: usize) {
    if engine.sources().is_empty() {
        return;
    }
    let chunked = tasks.iter().filter(|task| task.is_chunked());
    let max_len = engine.max_pack_entry_bytes();
    let recipes = chunked.map(|task| (task.digest, max_len)).collect();
    fetch_together(engine, recipes, max_workers);

    // A longer file is saved as a loose file, which a view can share.
    let max_len = engine.policy().pack_threshold();
    let mut wanted = Wanted::new();
    let mut recipes = Vec::new();
    let mut parts = 0;
    for task in tasks {
        if !task.is_chunked() {
            wanted.insert(task.digest, max_len);
        } else if let Ok(raw) = engine.get_local(&task.digest)
            && let Ok(recipe) = Recipe::decode(&raw)
        {
            parts += recipe.segments().len();
            recipes.push(recipe);
        }
        if wanted.len() + parts >= MAX_GROUP_LEN {
            let files = std::mem::take(&mut wanted);
            fetch_parts_together(engine, files, &recipes, max_workers);
            recipes.clear();
            parts = 0;
        }
    }
    fetch_parts_together(engine, wanted, &recipes, max_workers);
}

/// Directories by their digest.
type Directories = HashMap<[u8; DIGEST_SIZE], Vec<TreeEntry>>;

/// Read the directories below `root` that `norm_paths` selects, and fetch the missing ones of
/// each level together.
///
/// A store without sources has nothing to fetch, so the result is empty then. A directory
/// that cannot be read is left out, and so is what lies below it.
fn fetch_directories(
    engine: &ObjectEngine,
    root: &[u8; DIGEST_SIZE],
    norm_paths: &[String],
    max_workers: usize,
) -> Directories {
    let mut known = Directories::new();
    if engine.sources().is_empty() {
        return known;
    }
    let blocks = ReadOnlyBlockStore::new(engine);
    let max_len = engine.max_pack_entry_bytes();
    let mut level = vec![(String::new(), *root)];
    while !level.is_empty() {
        let wanted = level.iter().map(|(_, digest)| (*digest, max_len)).collect();
        fetch_together(engine, wanted, max_workers);
        let mut below = Vec::new();
        for (prefix, digest) in level {
            // Without paths to select, the same directory has the same content everywhere.
            if norm_paths.is_empty() && known.contains_key(&digest)
                || check_view_depth(&prefix).is_err()
            {
                continue;
            }
            let Ok(entries) = iter_directory(&blocks, &digest) else {
                continue;
            };
            for entry in entries.iter().filter(|entry| is_dir_kind(entry.kind())) {
                let rel = join_rel(&prefix, entry.name());
                if base_entry_in_sparse_scope(&rel, true, norm_paths) {
                    below.push((rel, *entry.digest().expect("dir digest")));
                }
            }
            known.insert(digest, entries);
        }
        level = below;
    }
    known
}

/// Write the file of every task on up to `max_workers` threads. The results are in the order
/// of `tasks`.
fn place_blobs(
    engine: &Arc<ObjectEngine>,
    tasks: &[BlobTask],
    writable: bool,
    max_workers: usize,
) -> Result<Vec<(MadeRung, StatCacheEntry)>> {
    fetch_for_blobs(engine, tasks, max_workers);
    let workers = max_workers.max(1).min(tasks.len());
    if workers <= 1 {
        return tasks
            .iter()
            .map(|task| task.place(engine, writable))
            .collect();
    }
    let next_idx = AtomicUsize::new(0);
    let failed: Mutex<Option<StoreError>> = Mutex::new(None);
    let placed = Mutex::new(Vec::with_capacity(tasks.len()));
    thread::scope(|s| {
        for _ in 0..workers {
            s.spawn(|| {
                let mut worker_out = Vec::new();
                while failed.lock().expect("err mutex").is_none() {
                    let i = next_idx.fetch_add(1, Ordering::Relaxed);
                    let Some(task) = tasks.get(i) else {
                        break;
                    };
                    match task.place(engine, writable) {
                        Ok(done) => worker_out.push((i, done)),
                        Err(err) => {
                            failed.lock().expect("err mutex").get_or_insert(err);
                            break;
                        }
                    }
                }
                placed.lock().expect("results mutex").extend(worker_out);
            });
        }
    });
    if let Some(err) = failed.into_inner().expect("err mutex") {
        return Err(err);
    }
    let mut placed = placed.into_inner().expect("results mutex");
    placed.sort_unstable_by_key(|(i, _)| *i);
    Ok(placed.into_iter().map(|(_, done)| done).collect())
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn create_view_at(
    engine: &Arc<ObjectEngine>,
    root_digest: &[u8; DIGEST_SIZE],
    at: &Path,
    profile: Profile,
    opts: &ViewOptions,
) -> Result<(ViewMarker, ViewStats)> {
    let writable = opts.writable;
    let materialize_sides = opts.materialize_sides;
    let norm_paths = normalize_sparse_paths(opts.paths.as_deref())?;
    if fs::symlink_metadata(at).is_ok() {
        return Err(StoreError::format(
            FormatErrorKind::ViewExists,
            format!("view destination {} already exists", at.display()),
        ));
    }
    let vid = match &opts.id {
        Some(id) => id.clone(),
        None => engine.random_hex_id(16),
    };
    check_root_names(engine, root_digest)?;
    // The store has every byte, so a view that a power loss damages is placed again. Flushing
    // each file takes most of the time of a checkout.
    let staged_dir = AtomicDir::new(at, Durability::Os)?;
    let stage = staged_dir.staging_path().to_path_buf();
    let adapter = ReadOnlyBlockStore::new(engine);
    // The portable profile escapes names that differ only by case on every file system.
    let folds = profile == Profile::Permissive && {
        let probe = stage.join("probe");
        map_io(fs::create_dir(&probe), "create_dir", &probe)?;
        let folds = ignores_case(&stage, "probe");
        map_io(fs::remove_dir(&probe), "remove_dir", &probe)?;
        folds
    };

    let mut stats = ViewStats::default();
    let mut blob_tasks = Vec::new();
    let mut link_tasks: Vec<(PathBuf, String)> = Vec::new();
    let mut conflict_links: Vec<(PathBuf, String)> = Vec::new();
    let mut conflicts_map = BTreeMap::new();

    #[expect(clippy::too_many_arguments)]
    fn walk_stage(
        engine: &Arc<ObjectEngine>,
        adapter: &ReadOnlyBlockStore<'_>,
        directories: &Directories,
        stage_root: &Path,
        final_at: &Path,
        dir_digest: &[u8; DIGEST_SIZE],
        dst_dir: &Path,
        rel_raw_prefix: &str,
        rel_disk_prefix: &str,
        writable: bool,
        profile: Profile,
        folds: bool,
        materialize_sides: bool,
        norm_paths: &[String],
        stats: &mut ViewStats,
        blob_tasks: &mut Vec<BlobTask>,
        link_tasks: &mut Vec<(PathBuf, String)>,
        conflict_links: &mut Vec<(PathBuf, String)>,
        conflicts_map: &mut BTreeMap<String, ViewConflict>,
    ) -> Result<()> {
        check_view_depth(rel_raw_prefix)?;
        let entries = match directories.get(dir_digest) {
            Some(known) => known.clone(),
            None => iter_directory(adapter, dir_digest)?,
        };
        let names: Vec<&str> = entries.iter().map(TreeEntry::name).collect();
        let mapping = disk_names_for(&names, profile, folds)?;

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
                    chunked_size: chunked_size(entry.kind(), entry.size()),
                });
                stats.entries += 1;
            } else if is_dir_kind(entry.kind()) {
                if !ancestor {
                    map_io(fs::create_dir_all(&dst), "create_dir_all", &dst)?;
                }
                walk_stage(
                    engine,
                    adapter,
                    directories,
                    stage_root,
                    final_at,
                    entry.digest().expect("dir digest"),
                    &dst,
                    &rel_raw,
                    &rel_disk,
                    writable,
                    profile,
                    folds,
                    materialize_sides,
                    norm_paths,
                    stats,
                    blob_tasks,
                    link_tasks,
                    conflict_links,
                    conflicts_map,
                )?;
            } else if entry.kind() == EntryKind::Symlink {
                map_io(fs::create_dir_all(dst_dir), "create_dir_all", dst_dir)?;
                link_tasks.push((dst, entry.target().expect("symlink target").to_owned()));
                stats.entries += 1;
                stats.symlinks += 1;
            } else if entry.kind() == EntryKind::Conflict {
                let sides = if materialize_sides {
                    let siblings = mapping.keys().map(String::as_str);
                    sidecar_sides(entry.name(), entry.adds(), siblings)
                } else {
                    Vec::new()
                };
                let vc = materialize_conflict_entry(
                    engine, stage_root, &entry, &dst, writable, &sides, true, false,
                )?;
                conflicts_map.insert(rel_raw, vc);
                if let Some(target) = conflict_link(&entry) {
                    conflict_links.push((dst, target.to_owned()));
                }
                stats.entries += 1;
                stats.conflicts += 1;
            } else {
                stats.parked += 1;
            }
        }
        Ok(())
    }

    let directories = fetch_directories(engine, root_digest, &norm_paths, opts.max_workers);
    walk_stage(
        engine,
        &adapter,
        &directories,
        &stage,
        at,
        root_digest,
        &stage,
        "",
        "",
        writable,
        profile,
        folds,
        materialize_sides,
        &norm_paths,
        &mut stats,
        &mut blob_tasks,
        &mut link_tasks,
        &mut conflict_links,
        &mut conflicts_map,
    )?;

    for (link_dst, target) in &link_tasks {
        create_symlink(&stage, target, link_dst)?;
    }
    for (link_dst, target) in link_tasks.iter().chain(&conflict_links) {
        check_symlink_contained(&stage, link_dst, target)?;
    }

    let placed = place_blobs(engine, &blob_tasks, writable, opts.max_workers)?;
    let mut seeded_cache = BTreeMap::new();
    for (task, (rung, stat_entry)) in blob_tasks.into_iter().zip(placed) {
        stats.record_rung(rung);
        seeded_cache.insert(task.rel_raw, stat_entry);
    }

    let marker = ViewMarker::new(
        &vid,
        *root_digest,
        *engine.manifest().store_id(),
        ViewSettings {
            writable,
            profile,
            materialize_sides,
            paths: norm_paths,
        },
        conflicts_map,
    )?;
    // `create_new` neither follows a symlink nor replaces an entry of the tree.
    let stage_marker = stage.join(VIEW_MARKER_NAME);
    map_io(
        OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&stage_marker)
            .and_then(|mut file| file.write_all(&marker.encode())),
        "write_view_marker",
        &stage_marker,
    )?;
    if !writable {
        seal_readonly(&stage)?;
    }
    // Nobody can edit the files before the next line publishes them, so the time after the
    // last write is a safe reference, and it proves the files of a long checkout.
    let synced_at_ns = volume_time_after(engine, &stage, seeded_cache.values());
    staged_dir.commit_new()?;
    save_stat_cache(engine, at, seeded_cache, synced_at_ns)?;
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
        check_view_depth(prefix)?;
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

/// Check that everything the view with `marker` shows is stored here or in a source.
pub(crate) fn check_view_objects(engine: &ObjectEngine, marker: &ViewMarker) -> Result<()> {
    let mut objects = ObjectCheck {
        engine,
        seen: HashSet::new(),
    };
    for conflict in marker.conflicts().values() {
        for term in conflict.removes().iter().chain(conflict.adds()) {
            if let Some(digest) = term.digest() {
                objects.check_file(term.kind(), digest)?;
            }
        }
    }
    for entry in flatten_expected(engine, marker.root(), marker.paths())?.values() {
        if let Some(digest) = entry.digest() {
            objects.check_file(entry.kind(), digest)?;
        }
    }
    Ok(())
}

/// Looks for the objects of files, each object once.
struct ObjectCheck<'a> {
    engine: &'a ObjectEngine,
    seen: HashSet<[u8; DIGEST_SIZE]>,
}

impl ObjectCheck<'_> {
    fn check_file(&mut self, kind: EntryKind, digest: &[u8; DIGEST_SIZE]) -> Result<()> {
        if kind.is_chunked() {
            self.check_recipe(digest, 0)
        } else {
            self.check_object(digest)
        }
    }

    fn check_object(&mut self, digest: &[u8; DIGEST_SIZE]) -> Result<()> {
        if !self.seen.insert(*digest)
            || self.engine.has_local(digest)
            || self.engine.is_confirmed_by_sources(digest, None)?
        {
            return Ok(());
        }
        Err(StoreError::MissingObject {
            message: format!("object {} is not stored", hex_encode(digest)),
        })
    }

    fn check_recipe(&mut self, digest: &[u8; DIGEST_SIZE], depth: usize) -> Result<()> {
        if depth > MAX_RECIPE_DEPTH {
            return Err(StoreError::format(
                FormatErrorKind::MaxDepth,
                format!("recipe nests more than {MAX_RECIPE_DEPTH} span levels"),
            ));
        }
        if !self.seen.insert(*digest) {
            return Ok(());
        }
        let recipe = Recipe::decode(&self.engine.get(digest, None)?)?;
        for segment in recipe.segments() {
            match segment {
                RecipeSegment::Hole { .. } | RecipeSegment::Literal { .. } => {}
                RecipeSegment::Chunk { digest, .. } | RecipeSegment::Slice { digest, .. } => {
                    self.check_object(digest)?;
                }
                RecipeSegment::Span { digest, .. } => self.check_recipe(digest, depth + 1)?,
            }
        }
        Ok(())
    }
}

#[derive(Copy, Clone, PartialEq, Eq)]
enum Scope {
    Outside,
    /// Only a directory on the way to a sparse path.
    Ancestor,
    Inside,
}

fn scope_of(rel: &str, norm_paths: &[String]) -> Scope {
    if norm_paths.is_empty() || matches_sparse_target(rel, norm_paths) {
        Scope::Inside
    } else if rel.is_empty() || is_sparse_ancestor(rel, norm_paths) {
        Scope::Ancestor
    } else {
        Scope::Outside
    }
}

/// A root directory and the sparse paths a view shows of it.
#[derive(Copy, Clone)]
struct TreeScope<'a> {
    root: &'a [u8; DIGEST_SIZE],
    paths: &'a [String],
}

/// Reads the directories of one tree by path, each at most once.
struct TreeDirs<'a> {
    blocks: ReadOnlyBlockStore<'a>,
    root: [u8; DIGEST_SIZE],
    dirs: HashMap<String, Option<Arc<Vec<TreeEntry>>>>,
}

impl<'a> TreeDirs<'a> {
    fn new(engine: &'a ObjectEngine, root: [u8; DIGEST_SIZE]) -> Self {
        Self {
            blocks: ReadOnlyBlockStore::new(engine),
            root,
            dirs: HashMap::new(),
        }
    }

    /// Return the sorted entries of the directory `rel_dir`, or `None` when the tree has no
    /// such directory.
    fn list(&mut self, rel_dir: &str) -> Result<Option<Arc<Vec<TreeEntry>>>> {
        if let Some(known) = self.dirs.get(rel_dir) {
            return Ok(known.clone());
        }
        let digest = if rel_dir.is_empty() {
            Some(self.root)
        } else {
            self.entry(rel_dir)?
                .filter(|e| is_dir_kind(e.kind()))
                .and_then(|e| e.digest().copied())
        };
        let entries = match digest {
            Some(d) => Some(Arc::new(iter_directory(&self.blocks, &d)?)),
            None => None,
        };
        self.dirs.insert(rel_dir.to_owned(), entries.clone());
        Ok(entries)
    }

    fn entry(&mut self, rel: &str) -> Result<Option<TreeEntry>> {
        let (parent, leaf) = split_rel(rel);
        Ok(self.list(parent)?.and_then(|entries| {
            entries
                .binary_search_by(|e| e.name().as_bytes().cmp(leaf.as_bytes()))
                .ok()
                .map(|idx| entries[idx].clone())
        }))
    }
}

/// A leaf the target tree has and the base tree does not have in the same form.
struct NewLeaf {
    entry: TreeEntry,
    /// The base tree has a leaf at the same path.
    replaces: bool,
}

/// What an update changes, by logical path.
#[derive(Default)]
struct ViewDelta {
    /// Leaves to remove.
    removed: BTreeSet<String>,
    /// Leaves to write.
    written: BTreeMap<String, NewLeaf>,
    /// Directories that must exist, even when empty.
    made_dirs: BTreeSet<String>,
    /// Directories to remove when nothing is left in them.
    dropped_dirs: BTreeSet<String>,
}

impl ViewDelta {
    fn between(engine: &ObjectEngine, old: TreeScope<'_>, new: TreeScope<'_>) -> Result<Self> {
        let mut delta = Self::default();
        let blocks = ReadOnlyBlockStore::new(engine);
        delta.walk(
            &blocks,
            "",
            Some(old.root),
            Some(new.root),
            old.paths,
            new.paths,
        )?;
        Ok(delta)
    }

    fn walk(
        &mut self,
        blocks: &dyn BlockStore,
        prefix: &str,
        old_dir: Option<&[u8; DIGEST_SIZE]>,
        new_dir: Option<&[u8; DIGEST_SIZE]>,
        old_paths: &[String],
        new_paths: &[String],
    ) -> Result<()> {
        check_view_depth(prefix)?;
        if old_dir == new_dir {
            let same_scope = old_paths == new_paths
                || (scope_of(prefix, old_paths) == Scope::Inside
                    && scope_of(prefix, new_paths) == Scope::Inside);
            if same_scope {
                return Ok(());
            }
        }
        let load = |dir: Option<&[u8; DIGEST_SIZE]>, paths: &[String]| -> Result<Vec<TreeEntry>> {
            let Some(digest) = dir else {
                return Ok(Vec::new());
            };
            let mut entries = iter_directory(blocks, digest)?;
            entries.retain(|e| match scope_of(&join_rel(prefix, e.name()), paths) {
                Scope::Inside => true,
                Scope::Ancestor => is_dir_kind(e.kind()),
                Scope::Outside => false,
            });
            Ok(entries)
        };
        let mut old_iter = load(old_dir, old_paths)?.into_iter().peekable();
        let mut new_iter = load(new_dir, new_paths)?.into_iter().peekable();
        loop {
            let order = match (old_iter.peek(), new_iter.peek()) {
                (Some(o), Some(n)) => o.name().as_bytes().cmp(n.name().as_bytes()),
                (Some(_), None) => std::cmp::Ordering::Less,
                (None, Some(_)) => std::cmp::Ordering::Greater,
                (None, None) => return Ok(()),
            };
            let old = order.is_le().then(|| old_iter.next()).flatten();
            let new = order.is_ge().then(|| new_iter.next()).flatten();
            let name = old.as_ref().or(new.as_ref()).map_or("", TreeEntry::name);
            let rel = join_rel(prefix, name);

            let old_sub = old.as_ref().filter(|e| is_dir_kind(e.kind()));
            let new_sub = new.as_ref().filter(|e| is_dir_kind(e.kind()));
            if new_sub.is_some() && scope_of(&rel, new_paths) == Scope::Inside {
                self.made_dirs.insert(rel.clone());
            } else if old_sub.is_some() {
                self.dropped_dirs.insert(rel.clone());
            }
            if old_sub.is_some() || new_sub.is_some() {
                self.walk(
                    blocks,
                    &rel,
                    old_sub.and_then(TreeEntry::digest),
                    new_sub.and_then(TreeEntry::digest),
                    old_paths,
                    new_paths,
                )?;
            }
            let old_leaf = old.as_ref().filter(|_| old_sub.is_none());
            match new.filter(|e| !is_dir_kind(e.kind())) {
                Some(entry) => {
                    if old_leaf != Some(&entry) {
                        let replaces = old_leaf.is_some();
                        self.written.insert(rel, NewLeaf { entry, replaces });
                    }
                }
                None if old_leaf.is_some() => {
                    self.removed.insert(rel);
                }
                None => {}
            }
        }
    }

    /// Add what it takes to bring the paths `status` reports back to what `target` has.
    fn add_repairs(&mut self, target: &mut TreeDirs<'_>, status: &ViewStatus) -> Result<()> {
        let dirty = status.modified.iter().chain(&status.removed);
        for rel in dirty.chain(&status.conflicts) {
            if self.removed.contains(rel) || self.written.contains_key(rel) {
                continue;
            }
            match target.entry(rel)? {
                Some(entry) if is_dir_kind(entry.kind()) => {
                    self.made_dirs.insert(rel.clone());
                }
                Some(entry) => {
                    let leaf = NewLeaf {
                        entry,
                        replaces: true,
                    };
                    self.written.insert(rel.clone(), leaf);
                }
                None => {}
            }
        }
        Ok(())
    }

    /// Return the directories whose set of entries may change.
    fn touched_dirs(&self) -> BTreeSet<String> {
        self.removed
            .iter()
            .chain(self.written.keys())
            .chain(&self.made_dirs)
            .chain(&self.dropped_dirs)
            .flat_map(|rel| parents_of(rel))
            .map(str::to_owned)
            .collect()
    }

    /// Return the changed paths that would overwrite something in `dirty`: the path itself,
    /// a directory above it or anything below it.
    fn blocked_by(&self, dirty: &BTreeSet<&str>, user_removed: &[String]) -> Vec<String> {
        let at_or_above =
            |rel: &str| dirty.contains(rel) || parents_of(rel).any(|dir| dirty.contains(dir));
        let below = |rel: &str| {
            let prefix = format!("{rel}/");
            dirty
                .range(prefix.as_str()..)
                .next()
                .is_some_and(|d| d.starts_with(&prefix))
        };
        let mut blocked: BTreeSet<&str> = self
            .removed
            .iter()
            .chain(self.written.keys())
            .map(String::as_str)
            .filter(|rel| at_or_above(rel) || below(rel))
            .collect();
        blocked.extend(
            self.made_dirs
                .iter()
                .map(String::as_str)
                .filter(|rel| at_or_above(rel)),
        );
        // A file the user removed is in the way only of a new version of that file.
        blocked.extend(
            user_removed
                .iter()
                .map(String::as_str)
                .filter(|rel| self.written.get(*rel).is_some_and(|leaf| leaf.replaces)),
        );
        blocked.into_iter().map(str::to_owned).collect()
    }
}

/// Return whether the node at `path` is what `entry` describes, and for a file also its stat
/// cache entry.
fn node_equals_entry(
    engine: &Arc<ObjectEngine>,
    path: &Path,
    entry: &TreeEntry,
) -> Result<Option<Option<StatCacheEntry>>> {
    let meta = map_io(fs::symlink_metadata(path), "lstat", path)?;
    if entry.kind() == EntryKind::Symlink {
        let same = entry.target().is_some_and(|t| link_leads_to(path, t));
        return Ok(same.then_some(None));
    }
    let Some(digest) = entry.digest().filter(|_| entry.kind().is_file()) else {
        return Ok(None);
    };
    let executable = entry.kind().is_executable();
    if !meta.is_file()
        || meta.len() != entry.size()
        || (cfg!(unix) && file_is_executable(&meta) != executable)
        || !file_has_content(engine, path, digest, entry.kind().is_chunked())?
    {
        return Ok(None);
    }
    let stat = make_stat_entry(&meta, *digest, executable, entry.kind().is_chunked());
    Ok(Some(Some(stat)))
}

/// Return whether the file at `path` has the content of the blob or recipe `digest`.
fn file_has_content(
    engine: &Arc<ObjectEngine>,
    path: &Path,
    digest: &[u8; DIGEST_SIZE],
    is_chunked: bool,
) -> Result<bool> {
    if is_chunked {
        return bytes_match_recipe_strict(engine, digest, path);
    }
    let mut file = open_readonly_shared(path)?;
    let actual = digest_stream(&mut file, engine.manifest().algorithm())?;
    Ok(actual.as_bytes() == digest)
}

/// Drop from `delta` what the user's own changes already did, and return the dirty paths
/// that differ from the target.
///
/// `cache` receives the stat entries of the files found equal.
fn settle_dirty_paths<'s>(
    engine: &Arc<ObjectEngine>,
    disk: &mut DiskNames<'_>,
    target: &mut TreeDirs<'_>,
    delta: &mut ViewDelta,
    status: &'s ViewStatus,
    force: bool,
    cache: &mut BTreeMap<String, StatCacheEntry>,
) -> Result<BTreeSet<&'s str>> {
    let mut unsettled: BTreeSet<&str> =
        status.quarantined.iter().map(|q| q.path.as_str()).collect();
    let reported = status.modified.iter().chain(&status.added);
    for rel in reported.chain(&status.conflicts) {
        let Some(path) = disk.node(rel)? else {
            unsettled.insert(rel);
            continue;
        };
        if let Some(leaf) = delta.written.get(rel) {
            if is_real_dir(&path) && !leaf.replaces && read_dir_names(&path)?.is_empty() {
                // Replacing an empty directory loses nothing.
                continue;
            }
            match node_equals_entry(engine, &path, &leaf.entry)? {
                Some(stat) => {
                    delta.written.remove(rel);
                    if let Some(stat) = stat {
                        cache.insert(rel.clone(), stat);
                    }
                }
                None => {
                    unsettled.insert(rel);
                }
            }
            continue;
        }
        let becomes_dir = !force
            && is_real_dir(&path)
            && target.entry(rel)?.is_some_and(|e| is_dir_kind(e.kind()));
        if !becomes_dir {
            unsettled.insert(rel);
            continue;
        }
        // The user already made the directory. Status does not look into one that replaces a
        // file, so compare its files here.
        let prefix = format!("{rel}/");
        let below: Vec<String> = delta
            .written
            .range(prefix.clone()..)
            .take_while(|(path, _)| path.starts_with(&prefix))
            .map(|(path, _)| path.clone())
            .collect();
        let mut equal = Vec::new();
        let mut differs = false;
        for child in below {
            let Some(child_path) = disk.node(&child)? else {
                continue;
            };
            match node_equals_entry(engine, &child_path, &delta.written[&child].entry)? {
                Some(stat) => equal.push((child, stat)),
                None => differs = true,
            }
        }
        if differs {
            unsettled.insert(rel);
            continue;
        }
        delta.removed.remove(rel);
        for (child, stat) in equal {
            delta.written.remove(&child);
            if let Some(stat) = stat {
                cache.insert(child, stat);
            }
        }
    }
    Ok(unsettled)
}

/// Bring the view at `at` from its recorded tree to `target_root`.
///
/// Every object is read and staged before the first file of the view changes, and a failure
/// after that moves the old files back.
pub(crate) fn update_view_at(
    engine: &Arc<ObjectEngine>,
    at: &Path,
    marker: &ViewMarker,
    target_root: &[u8; DIGEST_SIZE],
    paths: Option<&[String]>,
    force: bool,
) -> Result<(ViewMarker, ViewStats)> {
    let profile = marker.profile();
    check_root_names(engine, target_root)?;
    let new_paths = match paths {
        Some(explicit) => normalize_sparse_paths(Some(explicit))?,
        None => marker.paths().to_vec(),
    };
    let synced_at_ns = volume_now_ns(engine, at);
    let mut next_cache = BTreeMap::new();
    let st = walk_status(engine, at, marker, None, Some(&mut next_cache))?;

    let old_scope = TreeScope {
        root: marker.root(),
        paths: marker.paths(),
    };
    let new_scope = TreeScope {
        root: target_root,
        paths: &new_paths,
    };
    let mut target = TreeDirs::new(engine, *target_root);
    let mut delta = ViewDelta::between(engine, old_scope, new_scope)?;
    if force {
        delta.add_repairs(&mut target, &st)?;
    }
    let touched = delta.touched_dirs();
    let mut new_conflicts: BTreeMap<String, ViewConflict> = marker
        .conflicts()
        .iter()
        .filter(|(rel, _)| !delta.removed.contains(*rel) && !delta.written.contains_key(*rel))
        .map(|(rel, vc)| (rel.clone(), vc.clone()))
        .collect();
    next_cache.retain(|rel, _| !delta.removed.contains(rel) && !delta.written.contains_key(rel));

    let mut disk = DiskNames::new(at, profile == Profile::Portable, profile);
    let unsettled = settle_dirty_paths(
        engine,
        &mut disk,
        &mut target,
        &mut delta,
        &st,
        force,
        &mut next_cache,
    )?;
    if !force {
        let blocked = delta.blocked_by(&unsettled, &st.removed);
        if !blocked.is_empty() {
            return Err(dirty_paths(at, &blocked));
        }
    }

    let mut stats = ViewStats::default();
    if !marker.writable() {
        unseal_dirs_writable_recursive(at)?;
    }

    let update_res = (|| -> Result<ViewMarker> {
        let mut edit = ViewEdit::begin(engine, disk, force)?;

        // Read everything the update needs into the staging directory.
        let mut blobs = Vec::new();
        let mut conflicts = HashMap::new();
        for (idx, (rel, leaf)) in delta.written.iter().enumerate() {
            let entry = &leaf.entry;
            if entry.kind().is_file() {
                blobs.push(BlobTask {
                    rel_raw: rel.clone(),
                    digest: *entry.digest().expect("blob digest"),
                    dst: edit.stage.join(format!("new-{idx}")),
                    executable: entry.kind().is_executable(),
                    chunked_size: chunked_size(entry.kind(), entry.size()),
                });
            } else if entry.kind() == EntryKind::Conflict {
                let staged = edit.stage.join(format!("new-{idx}"));
                let conflict = if conflict_link(entry).is_some() {
                    ViewConflict::new(entry.removes().to_vec(), entry.adds().to_vec(), None)?
                } else {
                    let sides = if marker.materialize_sides() {
                        let siblings = target.list(split_rel(rel).0)?.unwrap_or_default();
                        let siblings = siblings.iter().map(TreeEntry::name);
                        sidecar_sides(entry.name(), entry.adds(), siblings)
                    } else {
                        Vec::new()
                    };
                    materialize_conflict_entry(
                        engine,
                        &edit.stage,
                        entry,
                        &staged,
                        marker.writable(),
                        &sides,
                        true,
                        false,
                    )?
                };
                conflicts.insert(rel.as_str(), (staged, conflict));
            }
        }
        let staged = place_blobs(engine, &blobs, marker.writable(), UPDATE_WORKERS)?;
        let staged: HashMap<&str, (&BlobTask, MadeRung)> = blobs
            .iter()
            .zip(staged)
            .map(|(task, (rung, _))| (task.rel_raw.as_str(), (task, rung)))
            .collect();

        if !force {
            let mut occupied = Vec::new();
            for (rel, leaf) in &delta.written {
                if let Some((staged, _)) = conflicts.get(rel.as_str()) {
                    let adds = leaf.entry.adds();
                    occupied.extend(edit.occupied_sidecars(engine, rel, staged, adds)?);
                }
            }
            // A file of the old tree that goes away makes room itself.
            occupied.retain(|side| !delta.removed.contains(side));
            if !occupied.is_empty() {
                return Err(dirty_paths(at, &occupied));
            }
        }

        for rel in &delta.removed {
            edit.remove(rel)?;
        }
        for rel in delta.dropped_dirs.iter().rev() {
            edit.remove_empty_dir(rel)?;
        }
        for rel in &touched {
            if let Some(entries) = target.list(rel)? {
                let names: Vec<&str> = entries.iter().map(TreeEntry::name).collect();
                let wanted = disk_names_for(&names, profile, edit.disk.folds)?;
                edit.settle_names(rel, wanted)?;
            }
        }
        for rel in &delta.made_dirs {
            edit.ensure_dir(rel)?;
        }
        let mut links = Vec::new();
        for (rel, leaf) in &delta.written {
            let entry = &leaf.entry;
            if let Some((task, rung)) = staged.get(rel.as_str()) {
                let slot = edit.open_slot(rel, leaf.replaces, false)?;
                let dst = edit.fill(slot, task.dst.clone())?;
                let meta = map_io(fs::symlink_metadata(&dst), "lstat", &dst)?;
                next_cache.insert(
                    rel.clone(),
                    make_stat_entry(&meta, task.digest, task.executable, task.is_chunked()),
                );
                stats.entries += 1;
                stats.record_rung(*rung);
            } else if let Some((staged, conflict)) = conflicts.remove(rel.as_str()) {
                if let Some(link) = conflict_link(entry) {
                    links.push((rel, leaf.replaces, link));
                } else if fs::symlink_metadata(&staged).is_ok() {
                    let slot = edit.open_slot(rel, leaf.replaces, false)?;
                    edit.fill(slot, staged.clone())?;
                } else {
                    // The conflict has no form on disk.
                    edit.open_slot(rel, leaf.replaces, false)?;
                }
                edit.place_sidecars(rel, &staged, entry.adds().len())?;
                new_conflicts.insert(rel.clone(), conflict);
                stats.entries += 1;
                stats.conflicts += 1;
            } else if let Some(link) = entry.target() {
                links.push((rel, leaf.replaces, link));
                stats.entries += 1;
                stats.symlinks += 1;
            } else {
                if edit.disk.node(rel)?.is_some() {
                    edit.open_slot(rel, leaf.replaces, false)?;
                }
                stats.parked += 1;
            }
        }
        // Last, because Windows asks whether the target of a new symlink is a directory.
        for (rel, replaces, link) in links {
            let slot = edit.open_slot(rel, replaces, false)?;
            edit.fill_link(&slot, link)?;
        }
        edit.check_tree_links(engine, target_root, &new_paths)?;

        let updated_marker = ViewMarker::new(
            marker.view_id(),
            *target_root,
            *marker.store_id(),
            ViewSettings {
                paths: new_paths.clone(),
                ..marker.settings().clone()
            },
            new_conflicts,
        )?;
        write_view_marker(at, &updated_marker)?;
        edit.finish();
        if force {
            remove_stale_stages(at);
        }
        Ok(updated_marker)
    })();

    if !marker.writable() {
        let _ = seal_readonly(at);
    }
    let updated_marker = update_res?;
    save_stat_cache(engine, at, next_cache, synced_at_ns)?;
    Ok((updated_marker, stats))
}

/// Return the symlink target a modify/delete conflict shows on disk, if its surviving side
/// is a symlink.
fn conflict_link(entry: &TreeEntry) -> Option<&str> {
    match entry.adds() {
        [only] if !entry.removes().is_empty() => only.target(),
        _ => None,
    }
}

/// Delete the staging directories that interrupted updates left in the view at `at`.
fn remove_stale_stages(at: &Path) {
    for name in read_dir_names(at).unwrap_or_default() {
        if name.to_string_lossy().starts_with(STAGE_PREFIX) {
            let _ = remove_sealed_all(at.join(name));
        }
    }
}

pub(crate) fn resolve_conflict_at(
    engine: &Arc<ObjectEngine>,
    at: &Path,
    marker: &ViewMarker,
    rel_path: &str,
    choice: ConflictChoice,
    materialize_sides: bool,
) -> Result<ViewMarker> {
    let Some(vc) = marker.conflicts().get(rel_path).cloned() else {
        return Err(StoreError::format(
            FormatErrorKind::InvalidPath,
            format!(
                "path {rel_path:?} is not conflicted in view {}",
                at.display()
            ),
        ));
    };
    if !marker.writable() {
        unseal_dirs_writable_recursive(at)?;
    }

    let res = (|| -> Result<ViewMarker> {
        let profile = marker.profile();
        let disk = DiskNames::new(at, profile == Profile::Portable, profile);
        let mut edit = ViewEdit::begin(engine, disk, false)?;
        if materialize_sides {
            let staged = edit.stage.join("side");
            materialize_conflict_sidecars(
                engine,
                &edit.stage,
                &staged,
                vc.adds(),
                &sidecar_sides(split_rel(rel_path).1, vc.adds(), std::iter::empty()),
                marker.writable(),
                true,
                false,
            )?;
            let occupied = edit.occupied_sidecars(engine, rel_path, &staged, vc.adds())?;
            if !occupied.is_empty() {
                return Err(dirty_paths(at, &occupied));
            }
            edit.place_sidecars(rel_path, &staged, vc.adds().len())?;
            edit.finish();
            return Ok(marker.clone());
        }
        let (mut cached, synced_at_ns) = load_stat_cache(engine, at);
        cached.remove(rel_path);
        let term = match choice {
            ConflictChoice::Side(idx) => Some(vc.adds().get(idx).ok_or_else(|| {
                StoreError::format(
                    FormatErrorKind::OutOfRange,
                    format!(
                        "conflict side index {idx} out of range (0..{})",
                        vc.adds().len().saturating_sub(1)
                    ),
                )
            })?),
            ConflictChoice::Base => Some(vc.removes().first().ok_or_else(|| {
                StoreError::format(
                    FormatErrorKind::InvalidFormat,
                    format!("conflict at {rel_path:?} has no base term"),
                )
            })?),
            ConflictChoice::Delete | ConflictChoice::Working => None,
        };
        if let Some(term) = term {
            let placed = place_term(engine, &mut edit, rel_path, term, marker.writable())?;
            if let Some(path) = placed
                && let Some(d) = term.digest()
            {
                let meta = map_io(fs::symlink_metadata(&path), "lstat", &path)?;
                cached.insert(
                    rel_path.to_owned(),
                    make_stat_entry(
                        &meta,
                        *d,
                        term.kind().is_executable(),
                        term.kind().is_chunked(),
                    ),
                );
            }
        } else if choice == ConflictChoice::Delete {
            if let Some(path) = edit.disk.node(rel_path)? {
                edit.remove_node(rel_path, &path)?;
            }
            for dir in parents_of(rel_path).filter(|dir| !dir.is_empty()) {
                if !edit.remove_empty_dir(dir)? {
                    break;
                }
            }
        }
        edit.check_tree_links(engine, marker.root(), marker.paths())?;

        let mut remaining = marker.conflicts().clone();
        remaining.remove(rel_path);
        let updated_marker = ViewMarker::new(
            marker.view_id(),
            *marker.root(),
            *marker.store_id(),
            marker.settings().clone(),
            remaining,
        )?;
        write_view_marker(at, &updated_marker)?;
        edit.finish();
        sync_view_record_conflicts(engine, &updated_marker)?;
        save_stat_cache(engine, at, cached, synced_at_ns)?;
        Ok(updated_marker)
    })();

    if !marker.writable() {
        let _ = seal_readonly(at);
    }
    res
}

/// Remove materialised view `at` via [`livery_os::remove_sealed_all`] only when it is a real
/// directory whose `.strongroom-view` marker matches `expected_view_id`.
pub(crate) fn remove_view_dir(at: &Path, expected_view_id: &str) -> Result<()> {
    if !is_real_dir(at) {
        return Err(StoreError::format(
            FormatErrorKind::ViewMismatch,
            format!("view {} is no longer a directory", at.display()),
        ));
    }
    let marker_path = at.join(VIEW_MARKER_NAME);
    if !has_view_marker(at) {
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
    is_view: bool,
    should_unescape: bool,
    profile: Profile,
    allow_names: Option<BTreeSet<&'b str>>,
    exec_set: BTreeSet<String>,
    use_stat_cache: bool,
    cached: BTreeMap<String, StatCacheEntry>,
    /// The objects of `cached` that the store has and keeps during the batch.
    stored: HashSet<[u8; DIGEST_SIZE]>,
    synced_at_ns: u64,
    effective_threshold: Option<u64>,
    sparse_paths: Vec<String>,
    unresolved_conflicts: BTreeMap<String, ViewConflict>,
    unresolved_by_dir: BTreeMap<String, BTreeMap<String, ViewConflict>>,
    filter: Option<&'f mut dyn WalkFilter>,
    next_cache: BTreeMap<String, StatCacheEntry>,
    quarantined: Vec<QuarantinedPath>,
    skip_unstorable: bool,
    unstorable: Vec<QuarantinedPath>,
}

impl CollectWalkCtx<'_, '_, '_> {
    /// Return whether the walk found a name that makes it fail.
    ///
    /// It then goes on only to find the other such names, and stores nothing more.
    fn is_refused(&self) -> bool {
        !self.skip_unstorable && !self.unstorable.is_empty()
    }

    fn ingest_disk_leaf(
        &mut self,
        disk: &DiskBatchItem,
        rel: &str,
        base_entry: Option<&BaseEntryView<'_>>,
    ) -> Result<Option<TreeEntry>> {
        if self.is_refused() {
            return Ok(None);
        }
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
            && self.stored.contains(&prev.digest)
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
        check_view_depth(rel_prefix)?;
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
                Some(dir_p) if is_real_dir(dir_p) => {
                    let batch = read_sorted_logical_dir(
                        dir_p,
                        dir_p == self.at,
                        self.allow_names.as_ref(),
                        NameRules {
                            profile: self.profile,
                            unescape: self.should_unescape,
                            refuse_duplicates: !self.is_view,
                        },
                    )?;
                    if !tracked_only {
                        report_odd_names(
                            batch.odd,
                            rel_prefix,
                            self.filter.as_deref(),
                            &mut self.quarantined,
                            &mut self.unstorable,
                        );
                    }
                    batch.items
                }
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

            if self.is_refused() {
                return Ok((EntryKind::Tree, [0; DIGEST_SIZE], 0));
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

/// Return the profile under which the names in `at` are read and stored.
///
/// A view has its own (`marker`). The names of a permissive view of another store still have
/// to be names that this store takes.
fn collect_profile(
    engine: &ObjectEngine,
    at: &Path,
    wanted: Option<Profile>,
    marker: Option<&ViewMarker>,
    is_own: bool,
) -> Result<Profile> {
    let of_store = || engine.manifest().profile().unwrap_or(Profile::Portable);
    let Some(marker) = marker else {
        return Ok(wanted.unwrap_or_else(of_store));
    };
    match wanted {
        Some(wanted) if wanted != marker.profile() => Err(StoreError::format(
            FormatErrorKind::ViewMismatch,
            format!(
                "view {} has the profile {} and cannot be collected under {wanted}",
                at.display(),
                marker.profile()
            ),
        )),
        None if !is_own && marker.profile() == Profile::Permissive => Ok(of_store()),
        _ => Ok(marker.profile()),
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
    let marker_exists = has_view_marker(at);
    // Without the settings of the view its files cannot be read back as they were written.
    let found_marker = if marker_exists {
        Some(ViewMarker::decode(&read_bytes_retry(
            at.join(VIEW_MARKER_NAME),
        )?)?)
    } else {
        None
    };
    let is_own = found_marker
        .as_ref()
        .is_some_and(|vm| vm.store_id() == engine.manifest().store_id());
    let profile = collect_profile(&engine, at, opts.profile, found_marker.as_ref(), is_own)?;
    let effective_threshold = opts
        .chunk_threshold
        .or_else(|| engine.policy().chunk_threshold());
    if matches!(effective_threshold, Some(0)) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidPolicy,
            "chunk_threshold must be >= 1",
        ));
    }

    let should_unescape = match opts.unescape {
        UnescapeMode::Auto => found_marker
            .as_ref()
            .is_some_and(|vm| vm.profile() == Profile::Portable),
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
    // Taken before the walk: an edit made after it is newer than this.
    let next_synced_at_ns = if opts.use_stat_cache {
        volume_now_ns(&engine, at)
    } else {
        0
    };

    let view_marker = found_marker.filter(|_| is_own);
    let mut base_root_digest: Option<[u8; DIGEST_SIZE]> = None;
    let mut sparse_paths: Vec<String> = Vec::new();

    if let Some(ref vm) = view_marker {
        let _ = read_view_record(&engine, vm.view_id())?;
        let is_sparse = allow_names.is_none() && !vm.paths().is_empty();
        if is_sparse && !batch.has_visible(vm.root()) {
            // The entries that the view leaves out are in its tree alone.
            engine.ensure_local(vm.root())?;
        }
        if is_sparse || batch.has_visible(vm.root()) {
            let _ = batch.record_root_raw(*vm.root());
            base_root_digest = Some(*vm.root());
            if is_sparse {
                sparse_paths = vm.paths().to_vec();
            }
        }
    }

    let mut unresolved_conflicts: BTreeMap<String, ViewConflict> = BTreeMap::new();
    let mut resolved_conflict_paths: BTreeSet<String> = BTreeSet::new();
    if let Some(ref vm) = view_marker {
        let mut disk = DiskNames::new(at, should_unescape, profile);
        for (rel_path, vc) in vm.conflicts() {
            let disk_p = disk.node(rel_path)?;
            if is_conflict_unresolved(&engine, vc, disk_p.as_deref())? {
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
    let is_walked = |rel: &str| {
        let top = rel.split_once('/').map_or(rel, |(top, _)| top);
        allow_names.as_ref().is_none_or(|names| names.contains(top))
    };
    let stored = batch.record_stored(
        cached
            .iter()
            .filter(|(rel, _)| is_walked(rel))
            .map(|(_, entry)| entry.digest),
    )?;
    let mut ctx = CollectWalkCtx {
        batch,
        at,
        is_view: marker_exists,
        should_unescape,
        profile,
        allow_names,
        exec_set,
        use_stat_cache: opts.use_stat_cache,
        cached,
        stored,
        synced_at_ns,
        effective_threshold,
        sparse_paths,
        unresolved_conflicts,
        unresolved_by_dir,
        filter: filter_ref,
        next_cache: BTreeMap::new(),
        quarantined: Vec::new(),
        skip_unstorable: opts.skip_unstorable,
        unstorable: Vec::new(),
    };

    let (entry_kind, root_raw, _) = ctx.walk_dir(Some(at), "", base_root_digest.as_ref(), false)?;
    if ctx.is_refused() {
        ctx.unstorable
            .sort_by(|a, b| a.path.as_bytes().cmp(b.path.as_bytes()));
        return Err(unstorable_names(at, &ctx.unstorable, profile));
    }
    ctx.quarantined.append(&mut ctx.unstorable);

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
            vm.settings().clone(),
            remaining,
        )?;
        if !vm.writable() {
            unseal_dirs_writable_recursive(at)?;
        }
        let wres = write_view_marker(at, &updated_marker);
        if !vm.writable() {
            let _ = seal_readonly(at);
        }
        wres?;
        sync_view_record_conflicts(&engine, &updated_marker)?;
    }

    if opts.use_stat_cache {
        save_stat_cache(&engine, at, ctx.next_cache, next_synced_at_ns)?;
    }
    ctx.quarantined
        .sort_by(|a, b| a.path.as_bytes().cmp(b.path.as_bytes()));
    Ok(CollectedTree {
        digest: engine.wrap_digest(root_raw),
        kind: DirKind::from_entry_kind(entry_kind),
        quarantined: ctx.quarantined,
    })
}
