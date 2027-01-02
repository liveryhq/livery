//! Reading from a store on a web server.
//!
//! The server is a small one in this program. It waits before each answer, as long as a
//! message takes to a server in the same city (5 ms) or on another continent (50 ms).

use std::fs;
use std::io::{BufRead, BufReader, Write};
use std::net::{TcpListener, TcpStream};
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::thread;
use std::time::Duration;

use criterion::{BatchSize, BenchmarkId, Criterion, criterion_group, criterion_main};
use livery_strongroom::{
    Algorithm, CollectOptions, Digest, HttpSource, Source, Store, ViewOptions,
};

mod support;
use support::{KIB, MIB, Scratch, fill, new_store, options, random, slow, text};

/// Serve the files of `root` after a wait, and count the requests.
fn serve(root: &Path, wait: Duration) -> (String, Arc<AtomicUsize>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let requests = Arc::new(AtomicUsize::new(0));
    let (root, counted) = (root.to_path_buf(), Arc::clone(&requests));
    thread::spawn(move || {
        for connection in listener.incoming().flatten() {
            let (root, counted) = (root.clone(), Arc::clone(&counted));
            thread::spawn(move || answer(&connection, &root, wait, &counted));
        }
    });
    (url, requests)
}

fn answer(connection: &TcpStream, root: &Path, wait: Duration, counted: &AtomicUsize) {
    let _ = connection.set_nodelay(true);
    let mut lines = BufReader::new(connection).lines();
    while let Some(Ok(first)) = lines.next() {
        let mut range = None;
        for line in lines.by_ref().map_while(Result::ok) {
            if line.is_empty() {
                break;
            }
            let line = line.to_ascii_lowercase();
            if let Some(wanted) = line.strip_prefix("range: bytes=") {
                let (from, to) = wanted.trim().split_once('-').unwrap();
                range = Some((
                    from.parse::<usize>().unwrap(),
                    to.parse::<usize>().unwrap_or(usize::MAX),
                ));
            }
        }
        counted.fetch_add(1, Ordering::Relaxed);
        thread::sleep(wait);
        let path = first.split(' ').nth(1).unwrap().trim_start_matches('/');
        let (head, body) = match fs::read(root.join(path)) {
            Err(_) => ("404 Not Found\r\n".to_owned(), Vec::new()),
            Ok(body) => match range {
                None => ("200 OK\r\n".to_owned(), body),
                Some((from, to)) => {
                    let to = to.min(body.len() - 1);
                    let head = format!(
                        "206 Partial Content\r\nContent-Range: bytes {from}-{to}/{}\r\n",
                        body.len()
                    );
                    (head, body[from..=to].to_vec())
                }
            },
        };
        let mut out = format!(
            "HTTP/1.1 {head}Accept-Ranges: bytes\r\nContent-Length: {}\r\n\r\n",
            body.len()
        )
        .into_bytes();
        if !first.starts_with("HEAD") {
            out.extend_from_slice(&body);
        }
        let mut connection = connection;
        if connection.write_all(&out).is_err() {
            break;
        }
    }
}

fn reader(scratch: &Scratch, url: &str) -> Store {
    let mut with = options();
    with.sources = vec![Source::Http(HttpSource::new(url).unwrap())];
    Store::create(scratch.fresh("reader"), Algorithm::Sha256, &with).unwrap()
}

/// Print how many requests one run of `work` makes: each costs at least one wait.
fn report(name: &str, requests: &AtomicUsize, work: impl FnOnce()) {
    let before = requests.load(Ordering::Relaxed);
    work();
    let made = requests.load(Ordering::Relaxed) - before;
    eprintln!("{name}: {made} requests");
}

fn fetching(c: &mut Criterion) {
    let mut group = c.benchmark_group("fetch");
    let scratch = Scratch::new();
    let root = scratch.fresh("served");
    let store = new_store(&root);
    let small: Vec<Digest> = fill(&store, 50, 10 * KIB, 1);
    let large = fill(&store, 1, 32 * MIB, 2)[0];
    let folder = scratch.fresh("folder");
    for index in 0..200 {
        let part = folder.join(format!("part-{}", index % 10));
        fs::create_dir_all(&part).unwrap();
        fs::write(part.join(format!("{index}")), text(4 * KIB, index)).unwrap();
    }
    fs::write(folder.join("large"), random(8 * MIB, 3)).unwrap();
    let mut batch = store.batch().unwrap();
    let tree = batch
        .collect(&folder, &mut CollectOptions::default())
        .unwrap()
        .digest;
    batch.commit().unwrap();
    store.write_listing("listing.cbor", true).unwrap();

    for wait in [0, 5, 50] {
        let (url, requests) = serve(&root, Duration::from_millis(wait));
        let one_by_one = |reader: Store| {
            for digest in &small {
                reader.fetch(*digest, None).unwrap();
            }
        };
        let together = |reader: Store| reader.fetch_many(&small).unwrap();
        let place = |reader: Store| {
            reader
                .view(tree, scratch.fresh("view"), &ViewOptions::default())
                .unwrap();
        };
        let whole = |reader: Store| {
            reader.fetch(large, None).unwrap();
        };
        type Work<'a> = &'a dyn Fn(Store);
        let all: [(&str, Work<'_>); 4] = [
            ("50-small-one-by-one", &one_by_one),
            ("50-small-together", &together),
            ("one-of-32-MiB", &whole),
            ("place-folder-of-201-files", &place),
        ];
        for (name, work) in all {
            report(name, &requests, || work(reader(&scratch, &url)));
            group.bench_function(BenchmarkId::new(name, format!("{wait}-ms")), |b| {
                b.iter_batched(|| reader(&scratch, &url), work, BatchSize::PerIteration);
            });
        }
    }
    group.finish();
}

criterion_group! {
    name = benches;
    config = slow();
    targets = fetching
}
criterion_main!(benches);
