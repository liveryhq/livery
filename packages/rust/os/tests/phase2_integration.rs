//! Multi-threaded and cross-process integration tests for `LockFile` mutual exclusion,
//! child-process liveness and start-time probes, four-tier `clone_tree`, `seal_readonly`,
//! and `remove_sealed_all`.

use std::fs;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Barrier};
use std::thread;
use std::time::Duration;

use livery_os::{
    CloneOptions, Durability, LockFile, LockOptions, MadeRung, atomic_write, clone_tree,
    open_readonly_shared, process_alive, process_start_time, read_exact_at, remove_sealed_all,
    seal_readonly,
};

#[cfg(unix)]
fn spawn_short_sleeper() -> std::process::Child {
    Command::new("sleep")
        .arg("2")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap()
}

#[cfg(windows)]
fn spawn_short_sleeper() -> std::process::Child {
    Command::new("cmd")
        .args(["/C", "ping -n 4 127.0.0.1 >NUL"])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap()
}

#[test]
fn multithreaded_lockfile_exclusion_subprocess_liveness_and_sealed_clone_lifecycle() {
    let root = std::env::temp_dir().join(format!("livery-os-p2-int-{}", std::process::id()));
    let _ = remove_sealed_all(&root);
    fs::create_dir_all(&root).unwrap();

    // 1. Subprocess liveness + start_time before and after termination (`#1200`).
    let mut child = spawn_short_sleeper();
    let child_pid = child.id();
    assert!(process_alive(child_pid));
    let child_start = process_start_time(child_pid);
    assert!(child_start.is_some());

    let _ = child.kill();
    let _ = child.wait();
    assert!(!process_alive(child_pid));
    assert_eq!(process_start_time(child_pid), None);
    drop(child);

    // 2. Multi-threaded `LockFile` mutual exclusion across 4 contending workers.
    let lock_path = root.join("locks").join("pack.lock");
    let active_holders = Arc::new(AtomicUsize::new(0));
    let total_turns = Arc::new(AtomicUsize::new(0));
    let barrier = Arc::new(Barrier::new(4));
    let mut handles = Vec::new();

    for worker in 0..4usize {
        let lp = lock_path.clone();
        let active = Arc::clone(&active_holders);
        let turns = Arc::clone(&total_turns);
        let bar = Arc::clone(&barrier);
        handles.push(thread::spawn(move || {
            let opts = LockOptions {
                timeout: Duration::from_secs(10),
                stale_after: Some(Duration::from_secs(30)),
                initial_backoff: Duration::from_millis(1),
                max_backoff: Duration::from_millis(10),
            };
            bar.wait();
            for iter in 0..8usize {
                let tok = format!("worker-{worker}-iter-{iter}");
                let guard = LockFile::acquire_with_token(&lp, tok.as_bytes(), &opts).unwrap();
                let prev = active.fetch_add(1, Ordering::SeqCst);
                assert_eq!(prev, 0, "LockFile violated mutual exclusion");
                thread::yield_now();
                turns.fetch_add(1, Ordering::SeqCst);
                active.fetch_sub(1, Ordering::SeqCst);
                assert!(guard.release().unwrap());
            }
        }));
    }

    for h in handles {
        h.join().unwrap();
    }
    assert_eq!(total_turns.load(Ordering::SeqCst), 32);
    assert!(!lock_path.exists());

    // 3. End-to-end store -> sealed view materialisation -> shared offset read -> teardown (`#2429`).
    let store_pkg = root.join("store").join("pkg-a");
    fs::create_dir_all(store_pkg.join("bin")).unwrap();
    atomic_write(
        store_pkg.join("bin").join("tool"),
        b"ELF-MAGIC-PAYLOAD-DATA",
        Durability::Os,
    )
    .unwrap();
    atomic_write(
        store_pkg.join("manifest.txt"),
        b"version=1.0.0\n",
        Durability::Os,
    )
    .unwrap();
    seal_readonly(&store_pkg).unwrap();

    let view_pkg = root.join("views").join("active-tool");
    let rung = clone_tree(&store_pkg, &view_pkg, CloneOptions::READONLY).unwrap();
    assert!(matches!(
        rung,
        MadeRung::Clone | MadeRung::Hardlink | MadeRung::Copy
    ));
    seal_readonly(&view_pkg).unwrap();

    let shared = open_readonly_shared(view_pkg.join("bin").join("tool")).unwrap();
    let mut magic = [0u8; 7];
    read_exact_at(&shared, 10, &mut magic).unwrap();
    assert_eq!(&magic, b"PAYLOAD");
    drop(shared);

    remove_sealed_all(&view_pkg).unwrap();
    assert!(!view_pkg.exists());
    // Store package remains intact and read-only after hardlink/clone view teardown.
    assert!(
        fs::metadata(store_pkg.join("bin").join("tool"))
            .unwrap()
            .permissions()
            .readonly()
    );

    remove_sealed_all(&root).unwrap();
    assert!(!root.exists());
}
