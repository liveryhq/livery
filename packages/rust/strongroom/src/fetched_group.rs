//! Missing objects fetched from sources as a group, in few requests, and saved together.
//!
//! [`ObjectEngine::get`] sends a request for each object it fetches and saves each by itself,
//! which takes the seal lock and an index update, and makes a file. A checkout knows
//! beforehand which objects it will read, so it fetches them here first, and so does the
//! caller of `Store::fetch_many`. Objects that lie close together in a pack of a source come
//! in one request.

use std::cell::{Cell, RefCell};
use std::collections::{BTreeMap, HashMap};
use std::ops::ControlFlow;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Mutex, PoisonError};
use std::thread;

use crate::bundle::kind_hint_of;
use crate::digest::DIGEST_SIZE;
use crate::error::{Result, StoreError};
use crate::objects::{ObjectEngine, SourceIdentity, SourcePackRecord, is_connection_failure};
use crate::pack_stage::{PackStage, encode_entry};
use crate::tier::Tier;

/// How many unwanted bytes between two objects are read to save a request. They take about
/// as long as a message to a server nearby.
const MAX_GAP: u64 = 64 * 1024;

/// How many bytes one request asks for at most, unless a single object is longer. Each
/// worker keeps that many in memory.
const MAX_REQUEST: u64 = 8 * 1024 * 1024;

/// How many objects a caller looks for at a time. Their digests and places are in memory.
pub(crate) const MAX_GROUP_LEN: usize = 100_000;

/// The objects to fetch, each with the length above which it is left out.
pub(crate) type Wanted = BTreeMap<[u8; DIGEST_SIZE], u64>;

/// Objects that lie close together in one pack of a source.
struct Request {
    /// Position of the pack in the list of the source.
    pack: usize,
    offset: u64,
    length: u64,
    digests: Vec<[u8; DIGEST_SIZE]>,
}

/// Fetch and save those of `wanted` that are missing here and that a source has in a pack.
///
/// This only saves time, so it reports nothing: an object it could not fetch or save is
/// fetched by the read that needs it, which then reports why that fails. Objects that are
/// loose files in the source are left to those reads too, because each is a request of its
/// own in any case.
pub(crate) fn fetch_together(engine: &ObjectEngine, wanted: Wanted, max_workers: usize) {
    if engine.sources().is_empty()
        || !engine.tier().capabilities().conditional_put
        || engine.failed_to_save_lately()
    {
        return;
    }
    let mut missing = wanted;
    let mut index = engine.index_snapshot();
    missing.retain(|digest, _| !index.has(digest) && !engine.is_erased(digest));
    let group = FetchedGroup {
        engine,
        stage: Mutex::new(PackStage::new(engine, &engine.random_hex_id(16))),
        fetched: Mutex::new(Vec::new()),
        can_save: AtomicBool::new(true),
    };
    for source_idx in 0..engine.sources().len() {
        let asked = group.ask_source(source_idx, &mut missing, max_workers);
        if asked.is_break() {
            break;
        }
    }
    let _ = group.save(&mut group.stage.lock().unwrap_or_else(PoisonError::into_inner));
}

struct FetchedGroup<'a> {
    engine: &'a ObjectEngine,
    /// What is fetched and not saved yet: at most one pack.
    stage: Mutex<PackStage>,
    /// What the running round of requests brought.
    fetched: Mutex<Vec<[u8; DIGEST_SIZE]>>,
    /// Becomes `false` when saving fails, for example on a full disk.
    can_save: AtomicBool,
}

impl FetchedGroup<'_> {
    /// Fetch what one source has of `missing`, and take that out of it. The result is a
    /// break when no other source may be asked.
    fn ask_source(
        &self,
        source_idx: usize,
        missing: &mut Wanted,
        max_workers: usize,
    ) -> ControlFlow<()> {
        let engine = self.engine;
        let source = engine.sources()[source_idx].as_ref();
        if !source.capabilities().random_read {
            return ControlFlow::Continue(());
        }
        for refresh in [false, true] {
            if missing.is_empty() {
                return ControlFlow::Break(());
            }
            match engine.source_identity(source_idx, source, None) {
                Ok(SourceIdentity::Same) => return ControlFlow::Break(()),
                Ok(_) => {}
                Err(err) => return go_on_after(&err),
            }
            if refresh && !engine.may_refresh_listing(source_idx, source) {
                break;
            }
            let packs = match engine.source_packs(source_idx, source, None, refresh) {
                Ok(found) => found.packs,
                Err(err) => return go_on_after(&err),
            };
            let (requests, all_known) = self.plan(source_idx, source, &packs, missing);
            let work = PackReads {
                group: self,
                source_idx,
                source,
                packs: &packs,
            };
            let failure = work.run(&requests, max_workers);
            let fetched = self.fetched.lock().map(|mut all| std::mem::take(&mut *all));
            for digest in fetched.unwrap_or_default() {
                missing.remove(&digest);
            }
            if !self.can_save.load(Ordering::Relaxed) {
                return ControlFlow::Break(());
            }
            match failure {
                // The list names a pack that is gone, so it is out of date.
                Some(StoreError::MissingObject { .. }) => {}
                Some(err) => return go_on_after(&err),
                None if all_known => break,
                None => {}
            }
        }
        ControlFlow::Continue(())
    }

    /// Say which parts of which packs to read for `missing`, and whether the packs have all
    /// of it.
    fn plan(
        &self,
        source_idx: usize,
        source: &dyn Tier,
        packs: &[SourcePackRecord],
        missing: &Wanted,
    ) -> (Vec<Request>, bool) {
        let mut found = Vec::with_capacity(missing.len());
        let mut all_known = true;
        for (digest, max_len) in missing {
            let in_pack = packs.iter().enumerate().find_map(|(pack, record)| {
                let span = self
                    .engine
                    .remote_pack_span(source_idx, source, record, digest, None);
                // A span that is wrong is left to the read of the object.
                span.transpose().map(|span| (pack, span.ok()))
            });
            match in_pack {
                Some((pack, Some(span))) if span.row.plain_size <= *max_len => {
                    found.push((pack, span.row.offset, span.length, *digest));
                }
                Some(_) => {}
                None => all_known = false,
            }
        }
        found.sort_unstable();
        let mut requests: Vec<Request> = Vec::new();
        for (pack, offset, length, digest) in found {
            // These numbers come from the source, which can send any.
            let end = offset.saturating_add(length);
            if let Some(last) = requests.last_mut()
                && last.pack == pack
                && offset
                    <= last
                        .offset
                        .saturating_add(last.length)
                        .saturating_add(MAX_GAP)
                && end - last.offset <= MAX_REQUEST
            {
                last.length = last.length.max(end - last.offset);
                last.digests.push(digest);
            } else {
                requests.push(Request {
                    pack,
                    offset,
                    length,
                    digests: vec![digest],
                });
            }
        }
        (requests, all_known)
    }

    /// Keep an object that was verified, and save the others first when it fills a pack.
    fn keep(&self, digest: [u8; DIGEST_SIZE], data: &[u8], kind_hint: u8) -> Result<()> {
        let kind_hint = kind_hint.max(kind_hint_of(data));
        let entry = encode_entry(self.engine.policy(), digest, data, kind_hint)?;
        let mut stage = self.stage.lock().unwrap_or_else(PoisonError::into_inner);
        if !stage.has_room_for(entry.payload().len() as u64) {
            self.save(&mut stage)?;
        }
        stage.add(entry)?;
        drop(stage);
        let mut fetched = self.fetched.lock().unwrap_or_else(PoisonError::into_inner);
        fetched.push(digest);
        Ok(())
    }

    fn save(&self, stage: &mut PackStage) -> Result<()> {
        if stage.is_empty() {
            return Ok(());
        }
        let saved = self.engine.persist_fetched_stage(stage);
        if saved.is_err() {
            self.can_save.store(false, Ordering::Relaxed);
            self.engine.note_failed_save();
        }
        saved
    }
}

/// A source that denies a request ends the search, and another failure only that source.
const fn go_on_after(err: &StoreError) -> ControlFlow<()> {
    if matches!(err, StoreError::PolicyDenied { .. }) {
        ControlFlow::Break(())
    } else {
        ControlFlow::Continue(())
    }
}

/// Requests to the packs of one source.
struct PackReads<'a> {
    group: &'a FetchedGroup<'a>,
    source_idx: usize,
    source: &'a dyn Tier,
    packs: &'a [SourcePackRecord],
}

impl PackReads<'_> {
    /// Send `requests` from up to `max_workers` threads, and return the failure that ended
    /// this early. Another failure, such as one bad reply, costs only its own request.
    fn run(&self, requests: &[Request], max_workers: usize) -> Option<StoreError> {
        let next = AtomicUsize::new(0);
        let stopped = AtomicBool::new(false);
        let failure = Mutex::new(None);
        let work = || {
            while !stopped.load(Ordering::Relaxed) {
                let Some(request) = requests.get(next.fetch_add(1, Ordering::Relaxed)) else {
                    break;
                };
                if let Err(err) = self.read(request)
                    && self.ends_round(&err)
                {
                    stopped.store(true, Ordering::Relaxed);
                    let mut failure = failure.lock().unwrap_or_else(PoisonError::into_inner);
                    failure.get_or_insert(err);
                }
            }
        };
        let workers = max_workers.max(1).min(requests.len());
        if workers <= 1 {
            work();
        } else {
            thread::scope(|scope| {
                for _ in 0..workers {
                    scope.spawn(work);
                }
            });
        }
        failure.into_inner().unwrap_or_else(PoisonError::into_inner)
    }

    /// Whether the other requests would fail like the one that gave `err`, or their objects
    /// could not be saved.
    fn ends_round(&self, err: &StoreError) -> bool {
        matches!(
            err,
            StoreError::PolicyDenied { .. } | StoreError::MissingObject { .. }
        ) || is_connection_failure(err)
            || !self.group.can_save.load(Ordering::Relaxed)
    }

    /// Read one part of a pack, and keep every object of it that is intact.
    fn read(&self, request: &Request) -> Result<()> {
        let pack = &self.packs[request.pack];
        let bytes = self
            .source
            .get_range(&pack.0, request.offset, request.length, None)?;
        // A dictionary or a base that lies elsewhere in the pack serves many objects. They are
        // small as a rule, and those that do not fit are asked for again.
        let elsewhere: RefCell<HashMap<u64, Vec<u8>>> = RefCell::default();
        let room = Cell::new(MAX_REQUEST);
        let read = |offset: u64, length: u64| {
            let inside = offset
                .checked_sub(request.offset)
                .and_then(|start| usize::try_from(start).ok())
                .and_then(|start| bytes.get(start..)?.get(..usize::try_from(length).ok()?));
            if let Some(part) = inside {
                return Ok(part.to_vec());
            }
            if let Some(part) = elsewhere.borrow().get(&offset) {
                return Ok(part.clone());
            }
            let part = self.source.get_range(&pack.0, offset, length, None)?;
            if let Some(left) = room.get().checked_sub(length) {
                room.set(left);
                elsewhere.borrow_mut().insert(offset, part.clone());
            }
            Ok(part)
        };
        for digest in &request.digests {
            let object = self.group.engine.read_remote_pack_entry(
                self.source_idx,
                self.source,
                pack,
                digest,
                None,
                &read,
                0,
            );
            // The read of a damaged object asks for it again and reports the damage.
            let Ok(Some((data, kind_hint))) = object else {
                continue;
            };
            // Saving a version also updates the history, which a group does not do.
            if !data.starts_with(b"\x86\x44SRV1") {
                self.group.keep(*digest, &data, kind_hint)?;
            }
        }
        Ok(())
    }
}
