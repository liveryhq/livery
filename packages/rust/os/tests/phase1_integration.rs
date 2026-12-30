//! Multi-threaded integration tests for lock-free random-offset reads concurrent with
//! atomic file and directory replacements.

use std::fs;
use std::sync::{Arc, Barrier};
use std::thread;

use livery_os::{
    AtomicDir, Durability, Host, atomic_write, open_readonly_shared, read_bytes_retry,
    read_exact_at, set_background_qos, unlink_retry,
};

#[test]
fn concurrent_shared_readers_never_block_atomic_replacements_or_see_torn_data() {
    let root = std::env::temp_dir().join(format!("livery-os-p1-int-{}", std::process::id()));
    let _ = fs::remove_dir_all(&root);
    fs::create_dir_all(&root).unwrap();

    let state_path = root.join("state.bin");
    let frame_a = [b'A'; 4096];
    let frame_b = [b'B'; 4096];
    atomic_write(&state_path, &frame_a, Durability::Os).unwrap();

    // Hold a shared handle open across the entire atomic replacement + unlink sequence
    // to verify Windows `FILE_SHARE_DELETE` and Unix inode persistence.
    let pinned_handle = Arc::new(open_readonly_shared(&state_path).unwrap());

    let barrier = Arc::new(Barrier::new(5));
    let mut workers = Vec::new();

    for worker_id in 0..4usize {
        let b = Arc::clone(&barrier);
        let p = state_path.clone();
        let pinned = Arc::clone(&pinned_handle);
        workers.push(thread::spawn(move || {
            if worker_id == 3 {
                let _ = set_background_qos();
            }
            b.wait();
            for iter in 0..40usize {
                // Random-offset read on the pinned initial handle always reads `'A'`.
                let mut slice = [0u8; 64];
                let off = ((worker_id * 131 + iter * 73) % (4096 - 64)) as u64;
                read_exact_at(&pinned, off, &mut slice).unwrap();
                assert!(slice.iter().all(|&byte| byte == b'A'));

                // Fresh open + read sees either all `'A'` or all `'B'`, never torn bytes.
                let snap = read_bytes_retry(&p).unwrap();
                assert_eq!(snap.len(), 4096);
                let first = snap[0];
                assert!(first == b'A' || first == b'B');
                assert!(snap.iter().all(|&byte| byte == first));
            }
        }));
    }

    barrier.wait();
    for iter in 0..40usize {
        let payload = if iter % 2 == 0 { &frame_b } else { &frame_a };
        atomic_write(&state_path, payload, Durability::Os).unwrap();
    }

    for w in workers {
        w.join().unwrap();
    }

    // Even while `pinned_handle` remains open, unlinking `state_path` succeeds.
    assert!(unlink_retry(&state_path).unwrap());
    let mut tail = [0u8; 16];
    read_exact_at(&pinned_handle, 4080, &mut tail).unwrap();
    assert_eq!(&tail, &[b'A'; 16]);
    drop(pinned_handle);

    // Atomic directory swap and host round-trip sanity check.
    let view_dir = root.join("view");
    let stage1 = AtomicDir::new(&view_dir, Durability::Os).unwrap();
    fs::write(stage1.staging_path().join("marker"), b"gen1").unwrap();
    stage1.commit_new().unwrap();

    let stage2 = AtomicDir::new(&view_dir, Durability::Os).unwrap();
    fs::write(stage2.staging_path().join("marker"), b"gen2").unwrap();
    stage2.commit_replace().unwrap();
    assert_eq!(read_bytes_retry(view_dir.join("marker")).unwrap(), b"gen2");

    let host = Host::detect().unwrap();
    assert_eq!(Host::parse(host.as_str()).unwrap(), host);

    let _ = fs::remove_dir_all(&root);
}
