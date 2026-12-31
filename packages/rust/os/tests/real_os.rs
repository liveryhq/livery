//! Real-OS integration tests for `livery-os` without mocks.
//!
//! Covers:
//! - Multi-threaded 8-worker contention and real `SIGKILL`ed subprocess lock release.
//! - Real non-hardlink volume (`ExFAT` mounted via `hdiutil` on macOS) verifying
//!   `atomic_write`, `atomic_write_if_absent`, `AtomicDir`, `clone_file`, `clone_tree`,
//!   and `LockFile` succeed when `hard_link` and `clonefile` are unsupported by the kernel.

use std::fs;
use std::io::{BufRead, BufReader, Read};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::thread;
use std::time::Duration;

use livery_os::{LockFile, LockOptions, process_alive, process_start_time, remove_sealed_all};

static INTEGRATION_SEQ: AtomicU64 = AtomicU64::new(1);

struct ScratchDir(PathBuf);

impl ScratchDir {
    fn new(label: &str) -> Self {
        let seq = INTEGRATION_SEQ.fetch_add(1, Ordering::Relaxed);
        let path = std::env::temp_dir().join(format!(
            "livery-os-real-{}-{label}-{seq}",
            std::process::id()
        ));
        let _ = remove_sealed_all(&path);
        fs::create_dir_all(&path).unwrap();
        Self(path)
    }

    fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for ScratchDir {
    fn drop(&mut self) {
        let _ = remove_sealed_all(&self.0);
    }
}

const CHILD_LOCK_ENV: &str = "LIVERY_OS_TEST_HOLD_LOCK_PATH";

#[test]
fn child_lock_holder_entrypoint_and_sigkill_crash_recovery() {
    if let Ok(target) = std::env::var(CHILD_LOCK_ENV) {
        let guard = LockFile::acquire_with_token(&target, b"doomed-child", &LockOptions::default())
            .unwrap();
        println!("LOCKED");
        let mut sink = [0u8; 16];
        let _ = std::io::stdin().read(&mut sink);
        drop(guard);
        return;
    }

    let scratch = ScratchDir::new("sigkill-lock");
    let lock_path = scratch.path().join("crash.lock");

    // Spawn 4 rounds of real child processes that acquire `lock_path` and die via `kill()`
    // (`SIGKILL` on Unix, `TerminateProcess` on Windows) without running destructors.
    for round in 0..4u32 {
        let exe = std::env::current_exe().unwrap();
        let mut child = Command::new(exe)
            .args([
                "--exact",
                "child_lock_holder_entrypoint_and_sigkill_crash_recovery",
                "--nocapture",
            ])
            .env(CHILD_LOCK_ENV, &lock_path)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();

        let child_pid = child.id();
        let stdout = child.stdout.take().unwrap();
        let mut reader = BufReader::new(stdout);
        let mut line = String::new();
        while reader.read_line(&mut line).unwrap() > 0 {
            if line.trim() == "LOCKED" {
                break;
            }
            line.clear();
        }
        assert_eq!(
            line.trim(),
            "LOCKED",
            "child failed to lock on round {round}"
        );

        // While the child is alive and holding the kernel lock, our non-blocking probe times out.
        let probe_err = LockFile::acquire_with_token(
            &lock_path,
            b"parent-probe",
            &LockOptions {
                timeout: Duration::from_millis(10),
                initial_backoff: Duration::from_millis(1),
                max_backoff: Duration::from_millis(4),
            },
        )
        .unwrap_err();
        assert_eq!(probe_err.code(), "lock_timeout");

        // Kill the child abruptly; before `wait()`, verify zombie detection works, then reap
        // and confirm the kernel released `lock_path` immediately.
        child.kill().unwrap();
        let wait_start = std::time::Instant::now();
        while process_alive(child_pid) && wait_start.elapsed() < Duration::from_secs(3) {
            thread::sleep(Duration::from_millis(5));
        }
        assert!(!process_alive(child_pid));
        assert_eq!(process_start_time(child_pid), None);
        let _ = child.wait().unwrap();

        let recovered = LockFile::acquire_with_token(
            &lock_path,
            format!("parent-recovered-{round}").as_bytes(),
            &LockOptions {
                timeout: Duration::from_secs(2),
                initial_backoff: Duration::from_millis(1),
                max_backoff: Duration::from_millis(10),
            },
        )
        .unwrap();
        assert!(recovered.release().unwrap());
    }
}

#[test]
fn eight_thread_lockfile_contention_stress_never_wedges_or_overlaps() {
    let scratch = ScratchDir::new("stress-8t");
    let lock_path = Arc::new(scratch.path().join("contended.lock"));
    let active = Arc::new(AtomicUsize::new(0));
    let total = Arc::new(AtomicUsize::new(0));

    let mut handles = Vec::new();
    for tid in 0..8usize {
        let lp = Arc::clone(&lock_path);
        let act = Arc::clone(&active);
        let tot = Arc::clone(&total);
        handles.push(thread::spawn(move || {
            let opts = LockOptions {
                timeout: Duration::from_secs(10),
                initial_backoff: Duration::from_micros(500),
                max_backoff: Duration::from_millis(10),
            };
            for iter in 0..20usize {
                let tok = format!("t{tid}-i{iter}");
                let guard = LockFile::acquire_with_token(lp.as_path(), tok.as_bytes(), &opts)
                    .expect("contended lock acquisition must never wedge");
                let prev = act.fetch_add(1, Ordering::SeqCst);
                assert_eq!(prev, 0, "two threads entered critical section concurrently");
                thread::yield_now();
                let after = act.fetch_sub(1, Ordering::SeqCst);
                assert_eq!(after, 1);
                tot.fetch_add(1, Ordering::SeqCst);
                assert!(guard.release().unwrap());
            }
        }));
    }

    for h in handles {
        h.join().unwrap();
    }
    assert_eq!(total.load(Ordering::SeqCst), 160);
    assert!(lock_path.is_file());
}

#[cfg(target_os = "macos")]
#[test]
fn real_mounted_exfat_volume_supports_atomic_clone_and_lock_without_hardlinks() {
    use livery_os::{
        AtomicDir, CloneMode, Durability, MadeRung, atomic_write, atomic_write_if_absent,
        clone_file, clone_tree, read_bytes_retry,
    };

    struct MountedExfat {
        mountpoint: PathBuf,
    }

    impl Drop for MountedExfat {
        fn drop(&mut self) {
            let _ = Command::new("/usr/bin/hdiutil")
                .args(["detach", "-force", "-quiet"])
                .arg(&self.mountpoint)
                .status();
        }
    }

    let scratch = ScratchDir::new("exfat");
    let dmg = scratch.path().join("nohardlink.dmg");
    let mountpoint = scratch.path().join("mnt");
    fs::create_dir_all(&mountpoint).unwrap();

    let create_ok = Command::new("/usr/bin/hdiutil")
        .args([
            "create",
            "-size",
            "16m",
            "-fs",
            "ExFAT",
            "-volname",
            "LIVERYEXFAT",
            "-quiet",
        ])
        .arg(&dmg)
        .status()
        .is_ok_and(|s| s.success());
    if !create_ok {
        return;
    }

    let attach_ok = Command::new("/usr/bin/hdiutil")
        .args([
            "attach",
            "-nobrowse",
            "-owners",
            "off",
            "-quiet",
            "-mountpoint",
        ])
        .arg(&mountpoint)
        .arg(&dmg)
        .status()
        .is_ok_and(|s| s.success());
    if !attach_ok {
        return;
    }
    let _guard = MountedExfat {
        mountpoint: mountpoint.clone(),
    };

    // Confirm the mounted ExFAT volume genuinely rejects `hard_link`.
    let probe_src = mountpoint.join("probe.txt");
    fs::write(&probe_src, b"exfat").unwrap();
    assert!(
        fs::hard_link(&probe_src, mountpoint.join("probe-hl.txt")).is_err(),
        "ExFAT volume unexpectedly permitted hardlinks"
    );

    // `atomic_write` and `atomic_write_if_absent` succeed without hardlinks.
    let state = mountpoint.join("state.bin");
    assert!(atomic_write_if_absent(&state, b"first", Durability::Full).unwrap());
    assert!(!atomic_write_if_absent(&state, b"second", Durability::Os).unwrap());
    assert_eq!(read_bytes_retry(&state).unwrap(), b"first");
    atomic_write(&state, b"replaced", Durability::Full).unwrap();
    assert_eq!(read_bytes_retry(&state).unwrap(), b"replaced");

    // `AtomicDir` commit_new and commit_replace succeed on ExFAT.
    let dir_target = mountpoint.join("view-dir");
    let ad1 = AtomicDir::new(&dir_target, Durability::Full).unwrap();
    fs::write(ad1.staging_path().join("f.txt"), b"v1").unwrap();
    ad1.commit_new().unwrap();
    assert_eq!(fs::read(dir_target.join("f.txt")).unwrap(), b"v1");

    let ad2 = AtomicDir::new(&dir_target, Durability::Os).unwrap();
    fs::write(ad2.staging_path().join("f.txt"), b"v2").unwrap();
    ad2.commit_replace().unwrap();
    assert_eq!(fs::read(dir_target.join("f.txt")).unwrap(), b"v2");

    // `clone_file` and `clone_tree` degrade cleanly to `MadeRung::Copy` and cache unsupported CoW.
    let cloned_file = mountpoint.join("cloned.bin");
    let rung_f = clone_file(&probe_src, &cloned_file, CloneMode::ReadOnly).unwrap();
    assert_eq!(rung_f, MadeRung::Copy);
    assert_eq!(fs::read(&cloned_file).unwrap(), b"exfat");

    let cloned_tree = mountpoint.join("cloned-view");
    let rung_t = clone_tree(&dir_target, &cloned_tree, CloneMode::Writable).unwrap();
    assert_eq!(rung_t, MadeRung::Copy);
    assert_eq!(fs::read(cloned_tree.join("f.txt")).unwrap(), b"v2");

    // `LockFile` acquires and releases cleanly on ExFAT.
    let exfat_lock = mountpoint.join("repo.lock");
    let lk = LockFile::acquire(&exfat_lock, &LockOptions::default()).unwrap();
    assert!(lk.release().unwrap());
}
