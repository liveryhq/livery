//! HTTP sources that fail, stall, send too much, or publish while a store reads from them.
//!
//! The tests count the requests that a server on the loopback interface receives.

use std::collections::HashMap;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::PathBuf;
use std::sync::atomic::{AtomicU32, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, mpsc};
use std::time::Duration;

use livery_strongroom::{
    Algorithm, Digest, DurabilityMode, EvictScope, FillPolicy, FolderSource, Grant, HttpMethod,
    HttpSource, HttpTier, HttpTierOptions, MemoryTier, NamespaceConfig, ObjectLocation, ObjectMeta,
    ObjectState, OriginHint, Source, StoragePolicy, Store, StoreError, StoreOptions, SweepOptions,
    Tier, TierCapabilities, TierListing, fetch_url,
};

type Result<T> = std::result::Result<T, StoreError>;

use super::{code, digest, sha, store_with};

/// Long enough that a loaded machine never reaches it.
const PATIENT: Duration = Duration::from_secs(60);

/// The wait for a server that never answers. Long enough that the server sees the request.
const SHORT: Duration = Duration::from_secs(1);

/// What the server does with one request.
enum Reply {
    /// Serve the key from the server's tier, honouring `Range`.
    Serve,
    /// Send these bytes and close the connection.
    Raw(Vec<u8>),
    /// Send these parts with a pause before each, then close the connection.
    Slow(Vec<Vec<u8>>, Duration),
    /// Send these bytes, then nothing until the client closes the connection.
    Stall(Vec<u8>),
    /// Answer this status with [`FLOOD`] chunks, then report whether the client took all of
    /// them.
    Flood(u16, mpsc::Sender<bool>),
}

/// Number of 1 MiB chunks that [`Reply::Flood`] offers, far more than sockets buffer.
const FLOOD: usize = 128;

/// Chooses the reply from the path and the number of earlier requests for that path.
type Script = dyn Fn(&str, usize) -> Reply + Send + Sync;

struct Server {
    url: String,
    /// The head of every request, in order of arrival.
    heads: Arc<Mutex<Vec<String>>>,
    tier: Arc<Mutex<Arc<MemoryTier>>>,
}

impl Server {
    fn start(
        tier: Arc<MemoryTier>,
        script: impl Fn(&str, usize) -> Reply + Send + Sync + 'static,
    ) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let heads = Arc::new(Mutex::new(Vec::new()));
        let tier = Arc::new(Mutex::new(tier));
        let (log, root) = (Arc::clone(&heads), Arc::clone(&tier));
        let script: Arc<Script> = Arc::new(script);
        std::thread::spawn(move || {
            let counts = Arc::new(Mutex::new(HashMap::new()));
            for stream in listener.incoming() {
                let Ok(stream) = stream else { return };
                let (log, root) = (Arc::clone(&log), Arc::clone(&root));
                let (script, counts) = (Arc::clone(&script), Arc::clone(&counts));
                std::thread::spawn(move || answer(stream, &log, &root, &counts, &*script));
            }
        });
        Self { url, heads, tier }
    }

    fn scripted(script: impl Fn(&str, usize) -> Reply + Send + Sync + 'static) -> Self {
        Self::start(Arc::new(MemoryTier::new()), script)
    }

    /// The number of requests for `path` so far.
    fn requests(&self, path: &str) -> usize {
        let heads = self.heads.lock().unwrap();
        heads
            .iter()
            .filter(|h| h.split(' ').nth(1) == Some(path))
            .count()
    }

    fn tier(&self) -> HttpTier {
        HttpTier::new(&self.url, &HttpTierOptions::default()).unwrap()
    }

    fn source(&self) -> Source {
        Source::Http(HttpSource::new(&self.url).unwrap())
    }

    fn origin(&self, digest: Digest, path: &str) -> Source {
        Source::Origin(OriginHint::new(digest, format!("{}{path}", self.url)).unwrap())
    }
}

fn answer(
    mut stream: TcpStream,
    log: &Mutex<Vec<String>>,
    root: &Mutex<Arc<MemoryTier>>,
    counts: &Mutex<HashMap<String, usize>>,
    script: &Script,
) {
    let mut head = Vec::new();
    let mut byte = [0u8; 1];
    while !head.ends_with(b"\r\n\r\n") {
        match stream.read(&mut byte) {
            Ok(1) => head.push(byte[0]),
            _ => return,
        }
    }
    let head = String::from_utf8(head).unwrap();
    let path = head.split(' ').nth(1).unwrap().to_owned();
    log.lock().unwrap().push(head.clone());
    let earlier = {
        let mut counts = counts.lock().unwrap();
        let count = counts.entry(path.clone()).or_insert(0);
        *count += 1;
        *count - 1
    };
    // A client that stops reading early closes the connection, so writes may fail.
    match script(&path, earlier) {
        Reply::Serve => {
            let tier = Arc::clone(&root.lock().unwrap());
            let _ = stream.write_all(&serve(&tier, &path, &head));
        }
        Reply::Raw(bytes) => {
            let _ = stream.write_all(&bytes);
        }
        Reply::Slow(parts, pause) => {
            for part in parts {
                std::thread::sleep(pause);
                if stream.write_all(&part).is_err() {
                    return;
                }
            }
        }
        Reply::Stall(bytes) => {
            let _ = stream.write_all(&bytes);
            let _ = stream.read(&mut byte);
        }
        Reply::Flood(code, taken) => {
            let chunk = vec![b'x'; 1 << 20];
            let head = format!("HTTP/1.1 {code} X\r\nconnection: close\r\n\r\n");
            let all = stream.write_all(head.as_bytes()).is_ok()
                && (0..FLOOD).all(|_| stream.write_all(&chunk).is_ok());
            let _ = taken.send(all);
        }
    }
}

fn serve(tier: &MemoryTier, path: &str, head: &str) -> Vec<u8> {
    let Ok(data) = tier.get(path.trim_start_matches('/'), None) else {
        return status(404, "");
    };
    let range = head
        .to_ascii_lowercase()
        .split("range: bytes=")
        .nth(1)
        .and_then(|rest| rest.split("\r\n").next().map(str::to_owned));
    let (code, body) = match &range {
        Some(range) => {
            let (first, last) = range.split_once('-').unwrap();
            let first: usize = first.parse().unwrap();
            let last = last.parse::<usize>().unwrap().min(data.len() - 1);
            (206, &data[first..=last])
        }
        None => (200, &data[..]),
    };
    let mut reply = reply_head(code, body.len());
    if !head.starts_with("HEAD") {
        reply.extend_from_slice(body);
    }
    reply
}

fn reply_head(code: u16, length: usize) -> Vec<u8> {
    format!("HTTP/1.1 {code} X\r\ncontent-length: {length}\r\nconnection: close\r\n\r\n")
        .into_bytes()
}

fn ok(body: &[u8]) -> Vec<u8> {
    let mut reply = reply_head(200, body.len());
    reply.extend_from_slice(body);
    reply
}

/// A reply without a body. `extra` is a header line with its line end, or empty.
fn status(code: u16, extra: &str) -> Vec<u8> {
    format!("HTTP/1.1 {code} X\r\n{extra}content-length: 0\r\nconnection: close\r\n\r\n")
        .into_bytes()
}

/// A tier with a store that holds one pack with these objects, and its listing.
fn published(objects: &[&[u8]]) -> Arc<MemoryTier> {
    let tier = Arc::new(MemoryTier::new());
    let mut opts = StoreOptions::new();
    opts.durability = Some(DurabilityMode::None);
    let store = Store::create_in(tier.clone(), Algorithm::Sha256, &opts).unwrap();
    publish(&store, objects);
    tier
}

fn publish(store: &Store, objects: &[&[u8]]) {
    let mut batch = store.batch().unwrap();
    for data in objects {
        batch.put(data).unwrap();
    }
    batch.commit().unwrap();
    store.build_listing("listing.cbor", true).unwrap();
}

fn put(store: &Store, data: &[u8]) {
    let mut batch = store.batch().unwrap();
    batch.put(data).unwrap();
    batch.commit().unwrap();
}

fn of(data: &[u8]) -> Digest {
    digest(sha(data))
}

/// A URL that nothing answers.
fn dead_url() -> String {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    format!("http://{}", listener.local_addr().unwrap())
}

struct TempDir(PathBuf);

impl TempDir {
    fn new() -> Self {
        static NEXT: AtomicU32 = AtomicU32::new(0);
        let dir = std::env::temp_dir().join(format!(
            "strongroom-http-sources-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        Self(dir)
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = livery_os::remove_sealed_all(&self.0);
    }
}

// ---------------------------------------------------------------------------------------
// Requests
// ---------------------------------------------------------------------------------------

#[test]
fn a_reply_that_stalls_times_out_and_is_not_asked_for_again() {
    for bytes in [
        Vec::new(),
        b"HTTP/1.1 200 X\r\ncontent-length: 9\r\n\r\nhalf".to_vec(),
    ] {
        let server = Server::scripted(move |_, _| Reply::Stall(bytes.clone()));
        let mut options = HttpTierOptions::default();
        options.connect_timeout = PATIENT;
        options.transfer_timeout = SHORT;
        let tier = HttpTier::new(&server.url, &options).unwrap();
        assert_eq!(code(tier.get("k", None)), "source_unavailable");
        assert_eq!(server.requests("/k"), 1);
    }
}

/// The whole body takes about three times the connect timeout, and each pause is a small part
/// of the transfer timeout.
#[test]
fn a_slow_body_that_keeps_arriving_outlasts_the_connect_timeout() {
    let data = b"slow but steady bytes";
    let server = Server::scripted(move |path, _| {
        if !path.starts_with("/objects/sha256/") {
            return Reply::Raw(status(404, ""));
        }
        let mut parts = vec![reply_head(200, data.len())];
        parts.extend(data.chunks(2).map(<[u8]>::to_vec));
        Reply::Slow(parts, Duration::from_millis(300))
    });
    let source = HttpSource::with_timeouts(&server.url, Duration::from_secs(1), PATIENT).unwrap();
    let store = store_with(|opts| opts.sources = vec![Source::Http(source)]);
    assert_eq!(store.get(of(data)).unwrap(), data);
}

#[test]
fn a_denied_or_absent_object_is_asked_for_once() {
    for (reply, want) in [
        (403, "policy_denied"),
        (404, "object_missing"),
        (500, "source_unavailable"),
    ] {
        let server = Server::scripted(move |_, _| Reply::Raw(status(reply, "")));
        assert_eq!(code(server.tier().get("k", None)), want);
        assert_eq!(server.requests("/k"), 1);
    }
}

#[test]
fn a_server_that_stays_busy_is_asked_three_times() {
    for busy in [429, 503] {
        let server = Server::scripted(move |_, _| Reply::Raw(status(busy, "retry-after: 0\r\n")));
        assert_eq!(code(server.tier().get("k", None)), "source_unavailable");
        assert_eq!(server.requests("/k"), 3);
    }
}

#[test]
fn a_busy_server_and_a_broken_connection_are_asked_again() {
    let failures = [
        status(429, "retry-after: 0\r\n"),
        status(503, ""),
        Vec::new(),
        b"HTTP/1.1 200 X\r\ncontent-length: 7\r\n\r\npay".to_vec(),
    ];
    for failure in failures {
        let server = Server::scripted(move |_, earlier| {
            Reply::Raw(if earlier == 0 {
                failure.clone()
            } else {
                ok(b"payload")
            })
        });
        assert_eq!(server.tier().get("k", None).unwrap(), b"payload");
        assert_eq!(server.requests("/k"), 2);
    }

    let server = Server::scripted(|_, earlier| {
        Reply::Raw(if earlier == 0 {
            status(503, "")
        } else {
            ok(b"payload")
        })
    });
    let url = format!("{}/k", server.url);
    let mut reply = fetch_url(&url, HttpMethod::Get, PATIENT, PATIENT, &[]).unwrap();
    let mut body = Vec::new();
    reply.read_to_end(&mut body).unwrap();
    assert_eq!(body, b"payload");
}

#[test]
fn a_range_reply_of_another_length_is_refused() {
    let (taken, was_taken) = mpsc::channel();
    let server = Server::scripted(move |path, _| {
        if path == "/long" {
            Reply::Flood(206, taken.clone())
        } else {
            Reply::Raw([&reply_head(206, 9)[..], b"012345678"].concat())
        }
    });
    let tier = server.tier();
    assert_eq!(
        code(tier.get_range("short", 0, 10, None)),
        "digest_mismatch"
    );
    assert_eq!(code(tier.get_range("long", 0, 10, None)), "digest_mismatch");
    drop(tier);
    assert!(!was_taken.recv().unwrap(), "the whole reply was read");
}

#[test]
fn a_body_above_its_limit_is_refused_while_it_arrives() {
    let (taken, was_taken) = mpsc::channel();
    let server = Server::scripted(move |path, _| match path {
        "/long" => Reply::Flood(200, taken.clone()),
        // Only the announced length is known to be too long.
        "/announced" => Reply::Stall(reply_head(200, 11)),
        _ => Reply::Raw(ok(b"0123456789")),
    });
    let mut options = HttpTierOptions::default();
    options.transfer_timeout = PATIENT;
    options.max_body_bytes = 10;
    let tier = HttpTier::new(&server.url, &options).unwrap();
    for key in ["long", "announced"] {
        assert_eq!(code(tier.get(key, None)), "out_of_range");
        assert_eq!(server.requests(&format!("/{key}")), 1);
    }
    assert_eq!(code(tier.get_at_most("fits", 9, None)), "out_of_range");
    assert_eq!(tier.get("fits", None).unwrap(), b"0123456789");

    // The limit of the call counts, and not the one of the tier.
    options.max_body_bytes = 0;
    let tier = HttpTier::new(&server.url, &options).unwrap();
    assert_eq!(tier.get_at_most("fits", 10, None).unwrap(), b"0123456789");
    drop(tier);
    assert!(!was_taken.recv().unwrap(), "the whole reply was read");
}

#[test]
fn a_server_without_ranges_is_not_read_past_the_body_limit() {
    let server = Server::scripted(|_, _| Reply::Raw(ok(b"0123456789")));
    let mut options = HttpTierOptions::default();
    options.max_body_bytes = 7;
    let tier = HttpTier::new(&server.url, &options).unwrap();
    assert_eq!(code(tier.get_range("k", 4, 4, None)), "out_of_range");
    assert_eq!(tier.get_range("k", 3, 4, None).unwrap(), b"3456");
}

#[test]
fn a_server_without_ranges_still_gives_the_range() {
    let server = Server::scripted(|_, _| Reply::Raw(ok(b"0123456789")));
    let tier = server.tier();
    assert_eq!(tier.get_range("k", 3, 4, None).unwrap(), b"3456");
    assert_eq!(code(tier.get_range("k", 8, 4, None)), "digest_mismatch");
}

#[test]
fn requests_ask_for_unencoded_bytes() {
    let server = Server::scripted(|_, _| Reply::Raw(ok(b"0123")));
    let tier = server.tier();
    tier.get("whole", None).unwrap();
    tier.get_range("range", 0, 4, None).unwrap();
    tier.head("head", None).unwrap();
    let url = format!("{}/url", server.url);
    fetch_url(&url, HttpMethod::Get, PATIENT, PATIENT, &[]).unwrap();

    let heads = server.heads.lock().unwrap();
    assert_eq!(heads.len(), 4);
    for head in heads.iter() {
        let lower = head.to_ascii_lowercase();
        assert!(
            lower.contains("\r\naccept-encoding: identity\r\n"),
            "{head}"
        );
    }
}

#[test]
fn listings_are_kept_by_key() {
    let tier = published(&[b"first"]);
    let one = tier.get("listing.cbor", None).unwrap();
    let store = Store::open_in(tier.clone(), &StoreOptions::new()).unwrap();
    publish(&store, &[b"second"]);
    let two = tier.get("listing.cbor", None).unwrap();
    tier.put("one.cbor", &one, false, None).unwrap();
    tier.put("two.cbor", &two, false, None).unwrap();

    let server = Server::start(tier, |_, _| Reply::Serve);
    let http = server.tier();
    for _ in 0..2 {
        assert_eq!(http.read_listing("one.cbor", None).unwrap().encode(), one);
        assert_eq!(http.read_listing("two.cbor", None).unwrap().encode(), two);
        assert_eq!(code(http.read_listing("none.cbor", None)), "object_missing");
    }
    assert_eq!(server.requests("/one.cbor"), 1);
    assert_eq!(server.requests("/two.cbor"), 1);
}

// ---------------------------------------------------------------------------------------
// Reading an object through sources
// ---------------------------------------------------------------------------------------

#[test]
fn a_source_that_is_down_is_unreachable_and_not_missing() {
    let down = Source::Http(HttpSource::new(dead_url()).unwrap());
    let store = store_with(|opts| opts.sources = vec![down]);
    assert_eq!(code(store.get(of(b"object"))), "source_unavailable");
}

#[test]
fn a_source_that_is_down_does_not_hide_the_next_one() {
    let server = Server::start(published(&[b"object"]), |_, _| Reply::Serve);
    let down = Source::Http(HttpSource::new(dead_url()).unwrap());
    let store = store_with(|opts| opts.sources = vec![down, server.source()]);
    assert_eq!(store.get(of(b"object")).unwrap(), b"object");
    assert_eq!(code(store.get(of(b"absent"))), "source_unavailable");
}

#[test]
fn a_store_opens_and_reads_its_own_objects_without_asking_an_http_source() {
    let server = Server::scripted(|_, _| Reply::Stall(Vec::new()));
    let source = HttpSource::with_timeouts(&server.url, PATIENT, SHORT).unwrap();
    let mut opts = StoreOptions::new();
    opts.durability = Some(DurabilityMode::None);
    opts.sources = vec![Source::Http(source)];
    let tier = published(&[b"here"]);
    let store = Store::open_in(tier, &opts).unwrap();
    assert_eq!(store.get(of(b"here")).unwrap(), b"here");
    assert_eq!(server.heads.lock().unwrap().len(), 0);

    // A source that does not answer costs one wait for each object that is not here.
    assert_eq!(code(store.get(of(b"absent"))), "source_unavailable");
    assert_eq!(server.heads.lock().unwrap().len(), 1);
}

#[test]
fn a_source_that_answers_everything_with_a_web_page_hides_no_local_data() {
    let server = Server::scripted(|_, _| Reply::Raw(ok(b"<html>please log in</html>")));
    let mut opts = StoreOptions::new();
    opts.sources = vec![server.source()];
    let store = Store::open_in(published(&[b"here"]), &opts).unwrap();
    assert_eq!(store.get(of(b"here")).unwrap(), b"here");
    assert_eq!(code(store.get(of(b"absent"))), "digest_mismatch");

    let good = Server::start(published(&[b"there"]), |_, _| Reply::Serve);
    opts.sources.push(good.source());
    let store = Store::open_in(published(&[b"here"]), &opts).unwrap();
    assert_eq!(store.get(of(b"there")).unwrap(), b"there");
}

#[test]
fn an_http_source_that_is_this_store_is_refused_on_first_use() {
    let tier = published(&[b"here"]);
    let server = Server::start(tier.clone(), |_, _| Reply::Serve);
    let mut opts = StoreOptions::new();
    opts.sources = vec![server.source()];
    let store = Store::open_in(tier, &opts).unwrap();
    for _ in 0..2 {
        assert_eq!(code(store.get(of(b"absent"))), "manifest_error");
        assert_eq!(store.get(of(b"here")).unwrap(), b"here");
    }
    assert_eq!(server.requests("/strongroom.cbor"), 1);
}

#[test]
fn a_source_with_an_unreadable_manifest_is_read_and_asked_for_it_once() {
    for reply in [status(404, ""), status(403, ""), status(500, ""), ok(b"?")] {
        let server = Server::start(published(&[b"one", b"two"]), move |path, _| {
            if path == "/strongroom.cbor" {
                Reply::Raw(reply.clone())
            } else {
                Reply::Serve
            }
        });
        let store = store_with(|opts| opts.sources = vec![server.source()]);
        for data in [b"one", b"two"] {
            assert_eq!(store.get(of(data)).unwrap(), data);
        }
        assert_eq!(server.requests("/strongroom.cbor"), 1);
    }
}

#[test]
fn a_listing_or_pack_index_that_failed_is_read_again() {
    for suffix in ["listing.cbor", ".idx"] {
        let server = Server::start(published(&[b"object"]), move |path, earlier| {
            if path.ends_with(suffix) && earlier == 0 {
                Reply::Raw(status(500, ""))
            } else {
                Reply::Serve
            }
        });
        // The clock stands still, so age does not cause the second read.
        let store = store_with(|opts| {
            opts.sources = vec![server.source()];
            *opts = opts.clone().with_clock_ns(|| 1_000);
        });
        assert_eq!(code(store.get(of(b"object"))), "source_unavailable");
        assert_eq!(store.get(of(b"object")).unwrap(), b"object");
    }
}

/// An origin with one pack for each object. The `.idx` of the last pack is damaged.
fn origin_with_a_damaged_index(objects: &[&[u8]]) -> Arc<MemoryTier> {
    let tier = Arc::new(MemoryTier::new());
    let store = Store::create_in(tier.clone(), Algorithm::Sha256, &StoreOptions::new()).unwrap();
    for data in objects {
        publish(&store, &[data]);
    }
    let last = of(objects[objects.len() - 1]);
    let pack = store.stat(last).unwrap().pack_name().unwrap().to_owned();
    let idx = format!("objects/pack/{}", pack.replace(".pack", ".idx"));
    tier.put(&idx, b"garbage", false, None).unwrap();
    tier
}

#[test]
fn a_damaged_pack_index_hides_only_its_own_pack() {
    let origin = origin_with_a_damaged_index(&[b"one", b"two", b"three"]);
    let server = Server::start(origin.clone(), |_, _| Reply::Serve);
    let other = Server::start(published(&[b"three"]), |_, _| Reply::Serve);
    for list in [true, false] {
        let store = store_with(|opts| {
            if list {
                opts.extra_tiers = vec![origin.clone()];
            } else {
                opts.sources = vec![server.source()];
            }
            *opts = opts.clone().with_clock_ns(|| 1_000);
        });
        assert_eq!(store.get(of(b"one")).unwrap(), b"one");
        // The corruption is still reported when the pack list is already known.
        for _ in 0..2 {
            assert_eq!(code(store.get(of(b"three"))), "digest_mismatch");
            assert_eq!(code(store.get(of(b"absent"))), "digest_mismatch");
        }
        assert_eq!(store.get(of(b"two")).unwrap(), b"two");
    }
    // One read of the listing serves all of these.
    assert_eq!(server.requests("/listing.cbor"), 1);

    let store = store_with(|opts| opts.sources = vec![server.source(), other.source()]);
    assert_eq!(store.get(of(b"three")).unwrap(), b"three");
}

#[test]
fn a_miss_reads_an_old_listing_again_but_not_a_new_one() {
    let origin = published(&[b"first"]);
    let server = Server::start(origin.clone(), |_, _| Reply::Serve);
    let now = Arc::new(AtomicU64::new(1_000));
    let clock = Arc::clone(&now);
    let store = store_with(|opts| {
        opts.sources = vec![server.source()];
        *opts = opts
            .clone()
            .with_clock_ns(move || clock.load(Ordering::SeqCst));
    });
    assert_eq!(store.get(of(b"first")).unwrap(), b"first");
    assert_eq!(server.requests("/listing.cbor"), 1);

    let publisher = Store::open_in(origin, &StoreOptions::new()).unwrap();
    publish(&publisher, &[b"second"]);
    for _ in 0..3 {
        assert_eq!(code(store.get(of(b"second"))), "object_missing");
    }
    assert_eq!(server.requests("/listing.cbor"), 1);

    now.fetch_add(5_000_000_000, Ordering::SeqCst);
    assert_eq!(store.get(of(b"second")).unwrap(), b"second");
    assert_eq!(server.requests("/listing.cbor"), 2);
    for _ in 0..3 {
        assert_eq!(code(store.get(of(b"absent"))), "object_missing");
    }
    assert_eq!(server.requests("/listing.cbor"), 2);
}

#[test]
fn a_listed_pack_that_is_gone_makes_the_listing_old() {
    let server = Server::start(published(&[b"first", b"second"]), |_, _| Reply::Serve);
    let store = store_with(|opts| {
        opts.sources = vec![server.source()];
        *opts = opts.clone().with_clock_ns(|| 1_000);
    });
    assert_eq!(store.get(of(b"first")).unwrap(), b"first");

    *server.tier.lock().unwrap() = published(&[b"second", b"third"]);
    assert_eq!(store.get(of(b"second")).unwrap(), b"second");
    assert_eq!(server.requests("/listing.cbor"), 2);
}

// ---------------------------------------------------------------------------------------
// Replies that are too long
// ---------------------------------------------------------------------------------------

/// The default limits stop a reply that announces a length no honest file has. Nothing of
/// the body is waited for.
#[test]
fn every_whole_file_read_from_a_source_has_a_default_limit() {
    for (suffix, want) in [
        ("/strongroom.cbor", "ok"),
        ("/listing.cbor", "out_of_range"),
        (".idx", "digest_mismatch"),
        ("", "out_of_range"),
    ] {
        let server = Server::start(published(&[b"object"]), move |path, _| {
            if path.ends_with(suffix) && (!suffix.is_empty() || path.contains("/sha256/")) {
                Reply::Stall(reply_head(200, 1 << 40))
            } else {
                Reply::Serve
            }
        });
        let store = store_with(|opts| opts.sources = vec![server.source()]);
        let data: &[u8] = if suffix.is_empty() {
            b"absent"
        } else {
            b"object"
        };
        assert_eq!(code(store.get(of(data))), want, "{suffix}");
    }
}

#[test]
fn a_store_reads_no_more_from_a_source_than_its_options_allow() {
    let (taken, was_taken) = mpsc::channel();
    let server = Server::scripted(move |path, _| {
        if path.contains("/sha256/") {
            Reply::Flood(200, taken.clone())
        } else {
            Reply::Raw(status(404, ""))
        }
    });
    for progress in [false, true] {
        let store = store_with(|opts| {
            opts.sources = vec![server.source()];
            opts.source_limits.object_bytes = 10;
            if progress {
                opts.progress = Some(Arc::new(|_| {}));
            }
        });
        assert_eq!(code(store.get(of(b"object"))), "out_of_range");
        drop(store);
        assert!(!was_taken.recv().unwrap(), "the whole reply was read");
    }

    let tmp = TempDir::new();
    let origin = published_loose(&[b"0123456789", b"0123456789a"]);
    let served = Server::start(origin.clone(), |_, _| Reply::Serve);
    for meta in origin.list("", None).unwrap() {
        let path = tmp.0.join(meta.key());
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, origin.get(meta.key(), None).unwrap()).unwrap();
    }
    let folder = Source::Folder(FolderSource::new(&tmp.0, FillPolicy::Copy));
    for (sources, tiers) in [
        (vec![served.source()], vec![]),
        (vec![folder], vec![]),
        (vec![], vec![origin as Arc<dyn Tier>]),
    ] {
        let store = store_with(|opts| {
            opts.sources = sources;
            opts.extra_tiers = tiers;
            opts.source_limits.object_bytes = 10;
        });
        assert_eq!(code(store.get(of(b"0123456789a"))), "out_of_range");
        assert_eq!(store.get(of(b"0123456789")).unwrap(), b"0123456789");

        // What could not be read back is kept.
        put(&store, b"0123456789a");
        assert_evict_refused(&store, b"0123456789a");
    }
}

#[test]
fn a_pack_entry_is_read_no_further_than_its_size_allows() {
    let origin = published(&[b"object"]);
    let listing = TierListing::decode(&origin.get("listing.cbor", None).unwrap()).unwrap();
    let huge = listing.packs().iter().map(|name| (name.clone(), 1 << 50));
    let lying = TierListing::new(
        *listing.store_id(),
        listing.packs().to_vec(),
        Vec::new(),
        huge.collect(),
    )
    .unwrap();
    origin
        .put("listing.cbor", &lying.encode(), false, None)
        .unwrap();
    let (taken, was_taken) = mpsc::channel();
    let server = Server::start(origin, move |path, _| {
        if path.ends_with(".pack") {
            Reply::Flood(206, taken.clone())
        } else {
            Reply::Serve
        }
    });
    let store = store_with(|opts| opts.sources = vec![server.source()]);
    assert_eq!(code(store.get(of(b"object"))), "digest_mismatch");
    drop(store);
    assert!(!was_taken.recv().unwrap(), "the whole reply was read");

    let store = store_with(|opts| {
        opts.sources = vec![server.source()];
        opts.policy =
            StoragePolicy::new(0, 1 << 20, 5, 3, NamespaceConfig::default(), None).unwrap();
        opts.max_pack_entry_bytes = 5;
    });
    assert_eq!(code(store.get(of(b"object"))), "out_of_range");
    assert!(was_taken.try_recv().is_err(), "the entry was asked for");
}

// ---------------------------------------------------------------------------------------
// Evicting what a source also has
// ---------------------------------------------------------------------------------------

fn loose_key(digest: Digest) -> String {
    let hex = digest.to_hex();
    format!("objects/sha256/{}/{}", &hex[..2], &hex[2..])
}

/// A tier with a store that holds these objects as loose files.
fn published_loose(objects: &[&[u8]]) -> Arc<MemoryTier> {
    let tier = published(&[]);
    for data in objects {
        tier.put(&loose_key(of(data)), data, false, None).unwrap();
    }
    tier
}

fn assert_evict_refused(store: &Store, data: &[u8]) {
    for scope in [EvictScope::LooseOnly, EvictScope::All] {
        assert!(!store.evict(of(data), scope).unwrap(), "{scope}");
        assert_eq!(store.get(of(data)).unwrap(), data);
    }
}

#[test]
fn evict_keeps_an_object_that_the_source_has_deleted_since_the_last_read() {
    let origin = published(&[b"object"]);
    let server = Server::start(origin.clone(), |_, _| Reply::Serve);
    let sources: [fn(&mut StoreOptions, &Server, &Arc<MemoryTier>); 2] = [
        |opts, _, origin| opts.extra_tiers = vec![origin.clone()],
        |opts, server, _| opts.sources = vec![server.source()],
    ];
    let stores = sources.map(|add| {
        store_with(|opts| {
            add(opts, &server, &origin);
            // The listing stays as new as it was at the first read.
            *opts = opts.clone().with_clock_ns(|| 1_000);
        })
    });
    for store in &stores {
        assert_eq!(store.get(of(b"object")).unwrap(), b"object");
    }

    let owner = Store::open_in(origin, &StoreOptions::new()).unwrap();
    let mut sweep = SweepOptions::default();
    sweep.grace_ns = -60_000_000_000;
    owner.sweep(&sweep).unwrap();
    assert_eq!(owner.state(of(b"object")).unwrap(), ObjectState::Absent);
    for store in &stores {
        assert_evict_refused(store, b"object");
    }
}

#[test]
fn evict_keeps_an_object_that_the_source_no_longer_lists() {
    let server = Server::start(published(&[b"object"]), |_, _| Reply::Serve);
    let now = Arc::new(AtomicU64::new(1_000));
    let clock = Arc::clone(&now);
    let store = store_with(|opts| {
        opts.sources = vec![server.source()];
        *opts = opts
            .clone()
            .with_clock_ns(move || clock.load(Ordering::SeqCst));
    });
    assert_eq!(store.get(of(b"object")).unwrap(), b"object");

    // The pack file is still there, and the source is about to delete it.
    let empty = published(&[]).get("listing.cbor", None).unwrap();
    let origin = Arc::clone(&server.tier.lock().unwrap());
    origin.put("listing.cbor", &empty, false, None).unwrap();
    now.fetch_add(5_000_000_000, Ordering::SeqCst);
    assert_evict_refused(&store, b"object");
}

#[test]
fn evict_keeps_an_object_that_the_source_answers_for_with_other_bytes() {
    let damaged_pack = published(&[b"object"]);
    for meta in damaged_pack.list("objects/pack/", None).unwrap() {
        if meta.key().ends_with(".pack") {
            let garbage = vec![0; usize::try_from(meta.size()).unwrap()];
            damaged_pack.put(meta.key(), &garbage, false, None).unwrap();
        }
    }
    let longer_file = published(&[]);
    longer_file
        .put(&loose_key(of(b"object")), b"a login page", false, None)
        .unwrap();
    for origin in [damaged_pack, longer_file] {
        let server = Server::start(origin, |_, _| Reply::Serve);
        let store = store_with(|opts| opts.sources = vec![server.source()]);
        put(&store, b"object");
        assert_evict_refused(&store, b"object");
    }

    let portal = Server::scripted(|_, _| Reply::Raw(ok(b"<html>")));
    let store = store_with(|opts| opts.sources = vec![portal.source()]);
    put(&store, b"object");
    assert_evict_refused(&store, b"object");
}

#[test]
fn evict_keeps_an_object_when_the_source_does_not_say_which_store_it_is() {
    for reply in [status(403, ""), status(500, ""), ok(b"?")] {
        let server = Server::start(published_loose(&[b"object"]), move |path, _| {
            if path == "/strongroom.cbor" {
                Reply::Raw(reply.clone())
            } else {
                Reply::Serve
            }
        });
        let store = store_with(|opts| opts.sources = vec![server.source()]);
        put(&store, b"object");
        assert_evict_refused(&store, b"object");
    }

    let down = Source::Http(HttpSource::new(dead_url()).unwrap());
    let store = store_with(|opts| opts.sources = vec![down]);
    put(&store, b"object");
    assert_evict_refused(&store, b"object");
}

#[test]
fn evict_refuses_a_source_that_is_this_store() {
    let tier = published(&[b"object"]);
    let server = Server::start(tier.clone(), |_, _| Reply::Serve);
    let mut opts = StoreOptions::new();
    opts.sources = vec![server.source()];
    let store = Store::open_in(tier, &opts).unwrap();
    for _ in 0..2 {
        let evicted = store.evict(of(b"object"), EvictScope::All);
        assert_eq!(code(evicted), "manifest_error");
        assert_eq!(store.get(of(b"object")).unwrap(), b"object");
    }
    assert_eq!(server.requests("/strongroom.cbor"), 1);
}

#[test]
fn evict_of_a_loose_file_needs_a_local_pack_that_can_be_read() {
    let tier = published(&[b"object"]);
    let key = loose_key(of(b"object"));
    tier.put(&key, b"object", false, None).unwrap();
    let open = || Store::open_in(tier.clone(), &StoreOptions::new()).unwrap();
    assert!(open().evict(of(b"object"), EvictScope::LooseOnly).unwrap());
    assert_eq!(code(tier.get(&key, None)), "object_missing");

    let store = open();
    let pack = store
        .stat(of(b"object"))
        .unwrap()
        .pack_name()
        .unwrap()
        .to_owned();
    tier.put(&key, b"object", false, None).unwrap();
    tier.put(&format!("objects/pack/{pack}"), &[0; 99], false, None)
        .unwrap();
    assert!(!store.evict(of(b"object"), EvictScope::LooseOnly).unwrap());
    assert_eq!(tier.get(&key, None).unwrap(), b"object");
}

/// Counts the listings of a read-only tier.
struct ListCounter(Arc<MemoryTier>, AtomicU32);

impl Tier for ListCounter {
    fn capabilities(&self) -> TierCapabilities {
        self.0.capabilities()
    }
    fn get(&self, key: &str, grant: Option<&Grant>) -> Result<Vec<u8>> {
        self.0.get(key, grant)
    }
    fn get_range(&self, key: &str, at: u64, len: u64, grant: Option<&Grant>) -> Result<Vec<u8>> {
        self.0.get_range(key, at, len, grant)
    }
    fn head(&self, key: &str, grant: Option<&Grant>) -> Result<ObjectMeta> {
        self.0.head(key, grant)
    }
    fn list(&self, prefix: &str, grant: Option<&Grant>) -> Result<Vec<ObjectMeta>> {
        self.1.fetch_add(1, Ordering::SeqCst);
        self.0.list(prefix, grant)
    }
    fn put(&self, _: &str, _: &[u8], _: bool, _: Option<&Grant>) -> Result<bool> {
        unreachable!("a source is only read")
    }
    fn cas(&self, _: &str, _: Option<&[u8]>, _: &[u8], _: Option<&Grant>) -> Result<bool> {
        unreachable!("a source is only read")
    }
    fn remove(&self, _: &str, _: Option<&Grant>) -> Result<()> {
        unreachable!("a source is only read")
    }
}

#[test]
fn evicting_many_objects_reads_the_listing_once() {
    let objects: Vec<Vec<u8>> = (0..20u8).map(|n| vec![n; 40]).collect();
    let packed: Vec<&[u8]> = objects[..10].iter().map(Vec::as_slice).collect();
    let loose: Vec<&[u8]> = objects[10..].iter().map(Vec::as_slice).collect();
    let origin = published(&packed);
    for data in &loose {
        origin.put(&loose_key(of(data)), data, false, None).unwrap();
    }
    let server = Server::start(origin.clone(), |_, _| Reply::Serve);
    let listed = Arc::new(ListCounter(origin, AtomicU32::new(0)));
    for list in [true, false] {
        let store = store_with(|opts| {
            if list {
                opts.extra_tiers = vec![listed.clone()];
            } else {
                opts.sources = vec![server.source()];
            }
            *opts = opts.clone().with_clock_ns(|| 1_000);
        });
        for data in &objects {
            put(&store, data);
        }
        put(&store, b"only here");
        for data in &objects {
            assert!(store.evict(of(data), EvictScope::All).unwrap());
            assert!(!store.evict(of(b"only here"), EvictScope::All).unwrap());
            assert_eq!(
                store.stat(of(data)).unwrap().location(),
                ObjectLocation::Absent
            );
        }
    }
    assert_eq!(server.requests("/listing.cbor"), 1);
    assert_eq!(server.requests("/strongroom.cbor"), 1);
    assert_eq!(listed.1.load(Ordering::SeqCst), 1);
}

// ---------------------------------------------------------------------------------------
// Explicit fetch
// ---------------------------------------------------------------------------------------

fn mirrors() -> Server {
    Server::scripted(|path, _| {
        Reply::Raw(match path {
            "/good" => ok(b"payload"),
            "/wrong" => ok(b"a login page"),
            "/cut" => b"HTTP/1.1 200 X\r\ncontent-length: 7\r\n\r\npay".to_vec(),
            "/denied" => status(403, ""),
            _ => status(404, ""),
        })
    })
}

fn store_on_disk(dir: &TempDir, name: &str, sources: Vec<Source>) -> Store {
    let mut opts = StoreOptions::new();
    opts.durability = Some(DurabilityMode::None);
    opts.sources = sources;
    Store::create(dir.0.join(name), Algorithm::Sha256, &opts).unwrap()
}

#[test]
fn fetch_goes_on_to_the_next_mirror() {
    let (server, tmp) = (mirrors(), TempDir::new());
    let want = of(b"payload");
    for first in ["missing", "wrong", "cut", "denied"] {
        let sources = ["good", first].map(|name| server.origin(want, &format!("/{name}")));
        let hint = OriginHint::new(want, format!("{}/{first}", server.url)).unwrap();
        let store = store_on_disk(&tmp, first, sources.to_vec());
        let path = store.fetch(want, Some(&hint)).unwrap();
        assert_eq!(std::fs::read(path).unwrap(), b"payload", "{first}");
    }
}

#[test]
fn fetch_reports_the_failure_that_says_most() {
    let (server, tmp) = (mirrors(), TempDir::new());
    let want = of(b"payload");
    for (index, (paths, expected)) in [
        (&["/missing"][..], "object_missing"),
        (&["/cut", "/missing"], "source_unavailable"),
        (&["/denied", "/cut", "/missing"], "policy_denied"),
        (&["/missing", "/wrong", "/denied"], "digest_mismatch"),
    ]
    .into_iter()
    .enumerate()
    {
        let sources = paths.iter().map(|path| server.origin(want, path)).collect();
        let store = store_on_disk(&tmp, &format!("s{index}"), sources);
        assert_eq!(code(store.fetch(want, None)), expected, "{paths:?}");
    }
}

#[test]
fn fetch_stops_at_the_limit_for_an_origin_and_goes_on_to_the_next_one() {
    let (taken, was_taken) = mpsc::channel();
    let server = Server::scripted(move |path, _| match path {
        "/endless" => Reply::Flood(200, taken.clone()),
        _ => Reply::Raw(ok(b"payload")),
    });
    let tmp = TempDir::new();
    let want = of(b"payload");
    let store = |name: &str, paths: &[&str], limit: u64| {
        let mut opts = StoreOptions::new();
        opts.sources = paths.iter().map(|path| server.origin(want, path)).collect();
        opts.source_limits.origin_bytes = limit;
        Store::create(tmp.0.join(name), Algorithm::Sha256, &opts).unwrap()
    };
    let short = store("short", &["/good"], 6);
    assert_eq!(code(short.fetch(want, None)), "out_of_range");
    assert_eq!(short.state(want).unwrap(), ObjectState::Absent);

    let store = store("next", &["/endless", "/good"], 7);
    store.fetch(want, None).unwrap();
    assert!(!was_taken.recv().unwrap(), "the whole reply was read");
}
