use std::error::Error as _;
use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::Duration;

#[cfg(unix)]
use crate::atomic::sys_posix_fsync_fd;
use crate::atomic::{
    MAX_FILENAME_BYTES, create_unique_staging, effective_parent, finish_claim_and_rename,
    finish_dir_commit_new, finish_dir_fsync_result, finish_fullfsync_rc, finish_linux_renameat2,
    finish_noreplace_dir_rename, finish_noreplace_publish, finish_unlink_result,
    format_staging_filename, is_already_exists_link_err, is_hardlink_unsupported_err,
    is_noreplace_unsupported_err, is_windows_transient_io_err, is_windows_transient_lock_code,
    next_retry_delay_us, publish_claim_and_rename_if_absent, publish_hardlink_if_absent,
    publish_if_absent, replace_existing_via_backup, retry_delay_us, retry_transient_io,
    sleep_micros, sync_parent_dir, sync_tree_contents, truncate_utf8_bound, validate_target_name,
    win32_verbatim_wide,
};
#[cfg(windows)]
use crate::clone::query_volume_cluster_size;
use crate::clone::{
    CloneCache, PrivateDirClone, align_up_cluster, apply_cloned_file_permissions, bytes_to_cstring,
    check_zero_syscall, cleanup_created_cow_dst, clone_file_with_cache, clone_tree_with_cache,
    cluster_size_from_win32, duplicate_extents_chunks, ensure_copy_created, finish_cow_attempt,
    finish_hardlink_result, is_posix_cow_unsupported_errno, is_windows_cow_unsupported_code,
    materialise_file_in_private_dir, resolve_nonexistent_path, resolve_nonexistent_path_with,
    stage_and_publish_cow_file,
};
use crate::error::map_io_pair;
use crate::host::{
    detect_host_with, env_var_opt, expand_tilde_with, loader_path_exists, user_dir_with,
};
use crate::io::{read_exact_at_with, retry_interrupted};
use crate::lock::{
    MAX_LOCK_TOKEN_LEN, acquire_kernel_lock_with, classify_lock_lstat,
    classify_macos_bsdinfo_status, classify_posix_kill, classify_try_lock_err,
    classify_win_exit_code, classify_win_open_null, compute_lock_sleep, decode_lock_record_slice,
    encode_lock_record_slice, finish_win_times, is_windows_sharing_violation_err,
    live_start_from_linux_proc_stat, locked_file_matches_path, macos_start_time_from_bsdinfo,
    open_lock_file_once, parse_linux_proc_stat_bytes, parse_linux_proc_stat_start_time,
    parse_u64_decimal, valid_posix_pid, validate_lock_token,
};
use crate::qos::{check_errno_return, combine_linux_qos, finish_qos_result};
use crate::seal::{
    TeardownFrame, classify_optional_lstat, finish_rmdir_result, process_teardown_child,
    sealed_posix_file_mode, unsealed_posix_dir_mode,
};
use crate::time::{
    MAX_UNIX_SECS, MIN_UNIX_SECS, UTC_TIMESTAMP_LEN, days_in_month, is_leap_year,
    system_time_delta_to_unix_secs,
};
use crate::*;

static TEST_DIR_SEQ: AtomicU64 = AtomicU64::new(1);

struct TempDir(PathBuf);

impl TempDir {
    fn new(label: &str) -> Self {
        let seq = TEST_DIR_SEQ.fetch_add(1, Ordering::Relaxed);
        let path = std::env::temp_dir().join(format!(
            "livery-os-unit-{}-{label}-{seq}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&path);
        fs::create_dir_all(&path).unwrap();
        Self(path)
    }

    fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = remove_sealed_all(&self.0);
    }
}

#[test]
fn os_error_codes_sources_and_display_cover_every_variant() {
    let e_io = OsError::io(
        "open",
        "/tmp/a",
        io::Error::new(io::ErrorKind::NotFound, "missing"),
    );
    assert_eq!(e_io.code(), "io");
    assert!(e_io.io_error().is_some());
    assert!(e_io.source().is_some());
    assert!(e_io.to_string().contains("open failed at /tmp/a"));

    let e_pair = OsError::io_pair(
        "rename",
        "/tmp/src",
        "/tmp/dst",
        io::Error::new(io::ErrorKind::PermissionDenied, "denied"),
    );
    assert_eq!(e_pair.code(), "io_pair");
    assert!(e_pair.io_error().is_some());
    assert!(e_pair.source().is_some());
    assert!(
        e_pair
            .to_string()
            .contains("rename failed from /tmp/src to /tmp/dst")
    );

    assert_eq!(
        map_io_pair(
            Err::<(), _>(io::Error::other("x")),
            "pair_op",
            Path::new("a"),
            Path::new("b")
        )
        .unwrap_err()
        .code(),
        "io_pair"
    );

    let others = [
        (
            OsError::ShortRead {
                offset: 10,
                expected: 8,
                actual: 3,
            },
            "short_read",
            "short read at offset 10",
        ),
        (
            OsError::OffsetOverflow {
                offset: u64::MAX,
                len: 4,
            },
            "offset_overflow",
            "overflows u64",
        ),
        (
            OsError::InvalidPath {
                op: "AtomicFile::new",
                path: PathBuf::from(""),
                reason: "no leaf",
            },
            "invalid_path",
            "rejected path",
        ),
        (
            OsError::DestinationExists {
                path: PathBuf::from("/tmp/exists"),
            },
            "destination_exists",
            "already exists",
        ),
        (
            OsError::LockTimeout {
                path: PathBuf::from("x.lock"),
                waited: Duration::from_millis(50),
            },
            "lock_timeout",
            "timed out",
        ),
        (
            OsError::InvalidLockToken { reason: "empty" },
            "invalid_lock_token",
            "invalid lock owner token",
        ),
        (
            OsError::UnsupportedHost {
                detail: "sparc".to_owned(),
            },
            "unsupported_host",
            "unsupported host: sparc",
        ),
        (
            OsError::MissingHomeDir { var: "HOME" },
            "missing_home_dir",
            "HOME is unset",
        ),
        (
            OsError::InvalidTimestamp {
                value: "bad".to_owned(),
                reason: "wrong length",
            },
            "invalid_timestamp",
            "invalid UTC timestamp",
        ),
    ];

    for (err, expected_code, snippet) in others {
        assert_eq!(err.code(), expected_code);
        assert!(err.io_error().is_none());
        assert!(err.source().is_none());
        assert!(err.to_string().contains(snippet));
    }
}

#[test]
fn shared_io_read_at_exact_short_read_and_overflow() {
    let dir = TempDir::new("io");
    let path = dir.path().join("pack.bin");
    fs::write(&path, b"0123456789abcdef").unwrap();

    let file = open_readonly_shared(&path).unwrap();
    let mut empty = [];
    assert_eq!(read_at(&file, 999, &mut empty).unwrap(), 0);
    read_exact_at(&file, u64::MAX, &mut empty).unwrap();

    let mut buf = [0u8; 6];
    assert_eq!(read_at(&file, 4, &mut buf).unwrap(), 6);
    assert_eq!(&buf, b"456789");

    read_exact_at(&file, 10, &mut buf).unwrap();
    assert_eq!(&buf, b"abcdef");

    let short = read_exact_at(&file, 12, &mut buf).unwrap_err();
    assert_eq!(short.code(), "short_read");

    let overflow = read_exact_at(&file, u64::MAX, &mut buf).unwrap_err();
    assert_eq!(overflow.code(), "offset_overflow");

    let mut chunked = [0u8; 5];
    let mut calls = 0usize;
    read_exact_at_with(0, &mut chunked, |off, dst| {
        calls += 1;
        dst[0] = b'a' + (off as u8);
        Ok(1)
    })
    .unwrap();
    assert_eq!(calls, 5);
    assert_eq!(&chunked, b"abcde");

    let mut tries = 0;
    let val = retry_interrupted(|| {
        tries += 1;
        if tries < 3 {
            Err(io::Error::new(io::ErrorKind::Interrupted, "eintr"))
        } else {
            Ok(42usize)
        }
    })
    .unwrap();
    assert_eq!(val, 42);
    assert_eq!(tries, 3);

    let missing = open_readonly_shared(dir.path().join("nope.bin")).unwrap_err();
    assert_eq!(missing.code(), "io");
}

#[test]
fn retry_backoff_math_and_transient_retry_engine() {
    assert_eq!(next_retry_delay_us(50_000, 50_000), 50_000);
    assert_eq!(next_retry_delay_us(40_000, 50_000), 50_000);
    assert_eq!(retry_delay_us(0, 0, 50_000), 0);
    assert_eq!(retry_delay_us(0, 60_000, 50_000), 50_000);
    assert_eq!(retry_delay_us(0, 2_000, 50_000), 2_000);
    assert_eq!(retry_delay_us(1, 2_000, 50_000), 3_000);
    assert_eq!(retry_delay_us(2, 2_000, 50_000), 4_500);
    assert_eq!(retry_delay_us(1, 1, 10), 2);
    assert_eq!(retry_delay_us(u32::MAX, 2_000, 50_000), 50_000);

    assert!(is_windows_transient_lock_code(5));
    assert!(is_windows_transient_lock_code(32));
    assert!(is_windows_transient_lock_code(33));
    assert!(!is_windows_transient_lock_code(2));
    assert!(is_windows_transient_io_err(&io::Error::from_raw_os_error(
        32
    )));
    assert!(!is_windows_transient_io_err(&io::Error::other("custom")));
    sleep_micros(1);

    let mut sleeps = Vec::new();
    let mut count = 0;
    let ok = retry_transient_io(
        4,
        |e| e.kind() == io::ErrorKind::PermissionDenied,
        |d| sleeps.push(d),
        || {
            count += 1;
            if count < 3 {
                Err(io::Error::new(io::ErrorKind::PermissionDenied, "locked"))
            } else {
                Ok("won")
            }
        },
    )
    .unwrap();
    assert_eq!(ok, "won");
    assert_eq!(sleeps, vec![2_000, 3_000]);

    let mut ran = 0;
    let err = retry_transient_io(
        0,
        |_| true,
        drop,
        || -> io::Result<()> {
            ran += 1;
            Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "still locked",
            ))
        },
    )
    .unwrap_err();
    assert_eq!(ran, 1);
    assert_eq!(err.kind(), io::ErrorKind::PermissionDenied);

    let mut non_trans = 0;
    let err2 = retry_transient_io(
        5,
        |_| false,
        drop,
        || -> io::Result<()> {
            non_trans += 1;
            Err(io::Error::new(io::ErrorKind::NotFound, "absent"))
        },
    )
    .unwrap_err();
    assert_eq!(non_trans, 1);
    assert_eq!(err2.kind(), io::ErrorKind::NotFound);
}

#[test]
fn atomic_file_durability_if_absent_drop_and_helpers() {
    let dir = TempDir::new("atomic-file");
    let nested = dir.path().join("sub").join("state.bin");

    atomic_write(&nested, b"v1", Durability::default()).unwrap();
    assert_eq!(read_bytes_retry(&nested).unwrap(), b"v1");

    atomic_write(&nested, b"v2-durable", Durability::Full).unwrap();
    assert_eq!(read_bytes_retry(&nested).unwrap(), b"v2-durable");

    assert!(!atomic_write_if_absent(&nested, b"v3", Durability::Os).unwrap());
    assert_eq!(read_bytes_retry(&nested).unwrap(), b"v2-durable");

    let fresh = dir.path().join("fresh.bin");
    assert!(atomic_write_if_absent(&fresh, b"first", Durability::Full).unwrap());
    assert_eq!(read_bytes_retry(&fresh).unwrap(), b"first");

    let staging_copy: PathBuf;
    {
        let mut af = AtomicFile::new(&fresh, Durability::Os).unwrap();
        assert_eq!(af.target_path(), fresh.as_path());
        staging_copy = af.staging_path().to_path_buf();
        assert!(staging_copy.is_file());
        af.write_all(b"aborted").unwrap();
        af.flush().unwrap();
    }
    assert!(!staging_copy.exists());
    assert_eq!(read_bytes_retry(&fresh).unwrap(), b"first");

    let race_target = dir.path().join("race.bin");
    let mut af_race = AtomicFile::new(&race_target, Durability::Os).unwrap();
    af_race.write_all(b"contender").unwrap();
    fs::write(&race_target, b"winner").unwrap();
    assert!(!af_race.commit_if_absent().unwrap());
    assert_eq!(read_bytes_retry(&race_target).unwrap(), b"winner");

    let mut closed_af = AtomicFile::new(dir.path().join("closed.bin"), Durability::Os).unwrap();
    let open_handle = closed_af.file.take().unwrap();
    finish_fullfsync_rc(0, || Ok(())).unwrap();
    finish_fullfsync_rc(-1, || open_handle.sync_all()).unwrap();
    #[cfg(unix)]
    {
        use std::os::fd::AsRawFd;
        sys_posix_fsync_fd(open_handle.as_raw_fd()).unwrap();
        assert!(sys_posix_fsync_fd(-1).is_err());
    }
    drop(open_handle);
    assert!(closed_af.write(b"x").is_err());
    assert!(closed_af.flush().is_err());
    closed_af.commit().unwrap();

    let mut closed_af2 = AtomicFile::new(dir.path().join("closed2.bin"), Durability::Os).unwrap();
    let _ = closed_af2.file.take();
    assert!(closed_af2.commit_if_absent().unwrap());

    // `create_unique_staging` collision retry AND non-collision error branch.
    let mut gen_idx = 0usize;
    let mut attempts = 0usize;
    let (chosen, val) = create_unique_staging(
        "test_stage",
        || {
            gen_idx += 1;
            PathBuf::from(format!("cand-{gen_idx}"))
        },
        |_| {
            attempts += 1;
            if attempts == 1 {
                Err(io::Error::new(io::ErrorKind::AlreadyExists, "taken"))
            } else {
                Ok(99usize)
            }
        },
    )
    .unwrap();
    assert_eq!(chosen, PathBuf::from("cand-2"));
    assert_eq!(val, 99);

    let stage_err = create_unique_staging(
        "test_stage",
        || PathBuf::from("bad"),
        |_| -> io::Result<()> { Err(io::Error::new(io::ErrorKind::PermissionDenied, "ro")) },
    )
    .unwrap_err();
    assert_eq!(stage_err.code(), "io");

    assert!(unlink_retry(&fresh).unwrap());
    assert!(!unlink_retry(&fresh).unwrap());
    let unlink_err = finish_unlink_result(
        &fresh,
        Err(io::Error::new(io::ErrorKind::PermissionDenied, "ro")),
    )
    .unwrap_err();
    assert_eq!(unlink_err.code(), "io");

    assert_eq!(effective_parent(Path::new("bare.txt")), Path::new("."));
    assert_eq!(
        validate_target_name("op", Path::new(""))
            .unwrap_err()
            .code(),
        "invalid_path"
    );
    assert!(is_already_exists_link_err(
        &io::Error::new(io::ErrorKind::AlreadyExists, "exists"),
        &race_target
    ));
    assert!(is_already_exists_link_err(
        &io::Error::new(io::ErrorKind::PermissionDenied, "denied"),
        &race_target
    ));
    let link_fail = publish_hardlink_if_absent(
        &dir.path().join("missing-src"),
        &dir.path().join("missing-dst"),
    )
    .unwrap_err();
    assert_eq!(link_fail.code(), "io_pair");

    let rep_fail = replace_atomic(
        dir.path().join("missing-replace-src"),
        dir.path().join("missing-replace-dst"),
    )
    .unwrap_err();
    assert_eq!(rep_fail.code(), "io_pair");

    sync_parent_dir(&race_target, Durability::Os).unwrap();
    sync_tree_contents(dir.path(), Durability::Os).unwrap();

    // UTF-8 boundary truncation and 255-byte filename staging invariants.
    assert_eq!(truncate_utf8_bound(b"hello", 10), 5);
    assert_eq!(truncate_utf8_bound(b"hello", 0), 0);
    let crabs = "🦀".repeat(64);
    let b1 = truncate_utf8_bound(crabs.as_bytes(), 5);
    assert_eq!(b1, 4);
    assert!(core::str::from_utf8(&crabs.as_bytes()[..b1]).is_ok());
    let staged_name = format_staging_filename(&crabs, 99999, 0xdead_beef, "cow.part");
    assert!(staged_name.len() <= MAX_FILENAME_BYTES);

    let name_255 = "x".repeat(MAX_FILENAME_BYTES);
    let path_255 = dir.path().join(&name_255);
    assert!(atomic_write_if_absent(&path_255, b"long-1", Durability::Os).unwrap());
    assert!(!atomic_write_if_absent(&path_255, b"long-2", Durability::Os).unwrap());
    atomic_write(&path_255, b"long-3", Durability::Os).unwrap();
    assert_eq!(read_bytes_retry(&path_255).unwrap(), b"long-3");

    // Win32 extended-length verbatim path encoding (`\\?\` and `\\?\UNC\`) for > 260-char paths.
    let to_u16_nul = |s: &str| -> Vec<u16> { s.encode_utf16().chain(Some(0)).collect() };
    assert_eq!(
        win32_verbatim_wide(&"C:\\dir\\file.txt".encode_utf16().collect::<Vec<_>>()),
        to_u16_nul("\\\\?\\C:\\dir\\file.txt")
    );
    assert_eq!(
        win32_verbatim_wide(&"\\\\srv\\share\\f.txt".encode_utf16().collect::<Vec<_>>()),
        to_u16_nul("\\\\?\\UNC\\srv\\share\\f.txt")
    );
    assert_eq!(
        win32_verbatim_wide(&"\\\\?\\C:\\already".encode_utf16().collect::<Vec<_>>()),
        to_u16_nul("\\\\?\\C:\\already")
    );
    assert_eq!(
        win32_verbatim_wide(&"\\\\.\\pipe\\foo".encode_utf16().collect::<Vec<_>>()),
        to_u16_nul("\\\\.\\pipe\\foo")
    );
    finish_linux_renameat2(0, io::Error::other("ignored"), 22).unwrap();
    assert_eq!(
        finish_linux_renameat2(-1, io::Error::from_raw_os_error(22), 22)
            .unwrap_err()
            .kind(),
        io::ErrorKind::Unsupported
    );
    assert_eq!(
        finish_linux_renameat2(-1, io::Error::from_raw_os_error(17), 22)
            .unwrap_err()
            .raw_os_error(),
        Some(17)
    );

    // Permission preservation across `AtomicFile` and `atomic_write` (`0o600` and `0o400`).
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let secret = dir.path().join("secret.key");
        fs::write(&secret, b"v1").unwrap();
        fs::set_permissions(&secret, fs::Permissions::from_mode(0o600)).unwrap();
        let mut af_sec = AtomicFile::new(&secret, Durability::Os).unwrap();
        assert_eq!(
            fs::metadata(af_sec.staging_path())
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o600
        );
        af_sec.write_all(b"v2").unwrap();
        af_sec.commit().unwrap();
        assert_eq!(
            fs::metadata(&secret).unwrap().permissions().mode() & 0o777,
            0o600
        );

        fs::set_permissions(&secret, fs::Permissions::from_mode(0o400)).unwrap();
        atomic_write(&secret, b"v3", Durability::Os).unwrap();
        assert_eq!(
            fs::metadata(&secret).unwrap().permissions().mode() & 0o777,
            0o400
        );
    }

    // `publish_if_absent`, `finish_noreplace_publish`, `finish_claim_and_rename`, and
    // `finish_dir_fsync_result` (including non-hardlink ExFAT fallback).
    finish_dir_fsync_result(dir.path(), Ok(())).unwrap();
    finish_dir_fsync_result(
        dir.path(),
        Err(io::Error::from(io::ErrorKind::InvalidInput)),
    )
    .unwrap();
    finish_dir_fsync_result(dir.path(), Err(io::Error::from_raw_os_error(45))).unwrap();
    assert_eq!(
        finish_dir_fsync_result(dir.path(), Err(io::Error::other("eio")))
            .unwrap_err()
            .code(),
        "io"
    );

    assert!(!publish_if_absent(&race_target, &race_target).unwrap());
    assert!(publish_hardlink_if_absent(&race_target, &race_target).is_ok_and(|v| !v));
    let hl_stage = dir.path().join("hl-stage.part");
    let hl_dst = dir.path().join("hl-dst.bin");
    fs::write(&hl_stage, b"hl-ok").unwrap();
    assert!(publish_hardlink_if_absent(&hl_stage, &hl_dst).unwrap());
    let _ = unlink_retry(&hl_stage);

    let claim_stage = dir.path().join("claim-stage.part");
    let claim_dst = dir.path().join("claim-dst.bin");
    fs::write(&claim_stage, b"claimed-payload").unwrap();
    assert!(publish_claim_and_rename_if_absent(&claim_stage, &claim_dst).unwrap());
    assert_eq!(fs::read(&claim_dst).unwrap(), b"claimed-payload");
    assert!(!publish_claim_and_rename_if_absent(&claim_dst, &claim_dst).unwrap());

    assert!(is_hardlink_unsupported_err(
        &io::Error::from_raw_os_error(45),
        &dir.path().join("absent-hl"),
    ));
    assert!(is_hardlink_unsupported_err(
        &io::Error::new(io::ErrorKind::PermissionDenied, "vfat-eperm"),
        &dir.path().join("absent-hl"),
    ));
    assert!(!is_hardlink_unsupported_err(
        &io::Error::new(io::ErrorKind::PermissionDenied, "exists"),
        &claim_dst,
    ));

    fn ok_unit() -> io::Result<()> {
        Ok(())
    }
    fn ok_bool() -> Result<bool> {
        Ok(true)
    }

    let ok_claim = dir.path().join("ok-claim.bin");
    assert!(finish_claim_and_rename(Ok(()), Path::new("s"), &ok_claim, ok_unit).unwrap());

    let rollback_claim = dir.path().join("rollback-claim.bin");
    fs::write(&rollback_claim, b"").unwrap();
    assert_eq!(
        finish_claim_and_rename(Ok(()), Path::new("s"), &rollback_claim, || {
            Err(io::Error::other("rename-failed"))
        })
        .unwrap_err()
        .code(),
        "io_pair"
    );
    assert!(!rollback_claim.exists());
    assert_eq!(
        finish_claim_and_rename(
            Err(io::Error::other("open-failed")),
            Path::new("s"),
            &dir.path().join("absent-claim"),
            ok_unit,
        )
        .unwrap_err()
        .code(),
        "io_pair"
    );

    assert!(is_noreplace_unsupported_err(&io::Error::from(
        io::ErrorKind::Unsupported
    )));
    assert!(is_noreplace_unsupported_err(&io::Error::from_raw_os_error(
        45
    )));
    assert!(!is_noreplace_unsupported_err(&io::Error::other("other")));
    assert!(finish_noreplace_publish(Ok(()), Path::new("s"), Path::new("t"), ok_bool).unwrap());
    assert!(
        !finish_noreplace_publish(
            Err(io::Error::new(io::ErrorKind::AlreadyExists, "dup")),
            Path::new("s"),
            &race_target,
            ok_bool,
        )
        .unwrap()
    );
    assert!(
        finish_noreplace_publish(
            Err(io::Error::from(io::ErrorKind::Unsupported)),
            Path::new("s"),
            Path::new("t"),
            ok_bool,
        )
        .unwrap()
    );
    assert_eq!(
        finish_noreplace_publish(
            Err(io::Error::new(io::ErrorKind::PermissionDenied, "ro")),
            Path::new("s"),
            &dir.path().join("absent-publish-dst"),
            ok_bool,
        )
        .unwrap_err()
        .code(),
        "io_pair"
    );
}

#[test]
fn atomic_dir_commit_new_replace_backup_rollback_and_drop() {
    let dir = TempDir::new("atomic-dir");
    let view = dir.path().join("tool@1.0");

    let dropped_stage: PathBuf;
    {
        let ad = AtomicDir::new(&view, Durability::Os).unwrap();
        assert_eq!(ad.target_path(), view.as_path());
        dropped_stage = ad.staging_path().to_path_buf();
        fs::write(dropped_stage.join("bin.txt"), b"temp").unwrap();
    }
    assert!(!dropped_stage.exists());

    let ad1 = AtomicDir::new(&view, Durability::Full).unwrap();
    fs::create_dir_all(ad1.staging_path().join("nested")).unwrap();
    fs::write(ad1.staging_path().join("v.txt"), b"1.0").unwrap();
    fs::write(ad1.staging_path().join("nested").join("child.txt"), b"ok").unwrap();
    let _ = create_test_file_symlink(Path::new("v.txt"), &ad1.staging_path().join("v-link"));
    ad1.commit_new().unwrap();
    assert_eq!(fs::read(view.join("v.txt")).unwrap(), b"1.0");

    fn ok_dir_unit() -> io::Result<()> {
        Ok(())
    }
    assert!(finish_noreplace_dir_rename(Ok(()), ok_dir_unit).is_ok());
    assert!(
        finish_noreplace_dir_rename(
            Err(io::Error::from(io::ErrorKind::Unsupported)),
            ok_dir_unit
        )
        .is_ok()
    );
    assert!(finish_noreplace_dir_rename(Err(io::Error::other("io")), ok_dir_unit).is_err());

    let ad_dup = AtomicDir::new(&view, Durability::Os).unwrap();
    let dup_err = ad_dup.commit_new().unwrap_err();
    assert_eq!(dup_err.code(), "destination_exists");

    let fresh_dir = dir.path().join("fresh-dir");
    let ad_fresh = AtomicDir::new(&fresh_dir, Durability::Os).unwrap();
    fs::write(ad_fresh.staging_path().join("a.txt"), b"fresh").unwrap();
    ad_fresh.commit_replace().unwrap();
    assert_eq!(fs::read(fresh_dir.join("a.txt")).unwrap(), b"fresh");

    let ad2 = AtomicDir::new(&view, Durability::Full).unwrap();
    fs::write(ad2.staging_path().join("v.txt"), b"2.0").unwrap();
    ad2.commit_replace().unwrap();
    assert_eq!(fs::read(view.join("v.txt")).unwrap(), b"2.0");

    let file_target = dir.path().join("was-file");
    fs::write(&file_target, b"plain").unwrap();
    let ad_over_file = AtomicDir::new(&file_target, Durability::Os).unwrap();
    fs::write(ad_over_file.staging_path().join("inside.txt"), b"dir-now").unwrap();
    ad_over_file.commit_replace().unwrap();
    assert_eq!(
        fs::read(file_target.join("inside.txt")).unwrap(),
        b"dir-now"
    );

    assert!(finish_dir_commit_new(Path::new("s"), &view, Ok(())).is_ok());
    let mapped_exists = finish_dir_commit_new(
        Path::new("s"),
        &view,
        Err(io::Error::new(io::ErrorKind::AlreadyExists, "exists")),
    )
    .unwrap_err();
    assert_eq!(mapped_exists.code(), "destination_exists");
    let mapped_io = finish_dir_commit_new(
        Path::new("s"),
        &dir.path().join("nonexistent-target"),
        Err(io::Error::other("io")),
    )
    .unwrap_err();
    assert_eq!(mapped_io.code(), "io_pair");

    let mut step = 0;
    let mut restored = false;
    let rb_err = replace_existing_via_backup(
        Path::new("stage"),
        Path::new("target"),
        Path::new("backup"),
        |from, to| {
            step += 1;
            if step == 1 {
                Ok(())
            } else if step == 2 {
                Err(io::Error::other("second rename failed"))
            } else {
                assert_eq!(from, Path::new("backup"));
                assert_eq!(to, Path::new("target"));
                restored = true;
                Ok(())
            }
        },
    )
    .unwrap_err();
    assert_eq!(rb_err.code(), "io_pair");
    assert!(restored);
}

#[test]
fn host_classification_detection_and_directory_resolution() {
    assert_eq!(ALL_HOSTS.len(), 8);
    assert_eq!(DEFAULT_HOSTS.len(), 6);

    for host in ALL_HOSTS {
        assert_eq!(host.to_string(), host.as_str());
        assert_eq!(host.as_str().parse::<Host>().unwrap(), host);
        assert_eq!(host.is_musl(), host.linux_libc() == Some(LinuxLibc::Musl));
        assert_eq!(
            Host::from_parts(
                host.platform().as_str(),
                host.arch().as_str(),
                host.linux_libc()
            )
            .unwrap(),
            host
        );
        let _ = host.platform().to_string();
        let _ = host.arch().to_string();
        if let Some(libc) = host.linux_libc() {
            assert_eq!(libc.to_string(), libc.as_str());
        }
    }

    assert_eq!(
        Host::from_parts("Darwin", "arm64", None).unwrap(),
        Host::MacosArm64
    );
    assert_eq!(
        Host::from_parts("Darwin", "x86_64", None).unwrap(),
        Host::MacosX64
    );
    assert_eq!(
        Host::from_parts("Windows", "AMD64", None).unwrap(),
        Host::WindowsX64
    );
    assert_eq!(
        Host::from_parts("Windows", "aarch64", None).unwrap(),
        Host::WindowsArm64
    );
    assert_eq!(
        Host::from_parts("Linux", "x86_64", None).unwrap(),
        Host::LinuxX64
    );
    assert_eq!(
        Host::from_parts("Linux", "aarch64", Some(LinuxLibc::Musl)).unwrap(),
        Host::LinuxArm64Musl
    );

    assert_eq!(
        Host::parse("freebsd-x64").unwrap_err().code(),
        "unsupported_host"
    );
    assert_eq!(
        Host::from_parts("FreeBSD", "x64", None).unwrap_err().code(),
        "unsupported_host"
    );
    assert_eq!(
        Host::from_parts("Linux", "riscv64", None)
            .unwrap_err()
            .code(),
        "unsupported_host"
    );
    assert_eq!(
        Host::from_parts("Darwin", "arm64", Some(LinuxLibc::Glibc))
            .unwrap_err()
            .code(),
        "unsupported_host"
    );

    let live = Host::detect().unwrap();
    assert!(ALL_HOSTS.contains(&live));
    assert_eq!(
        Host::detect_with_override(Some("LIVERY_OS_UNSET_TEST_PREFIX")).unwrap(),
        live
    );
    let _ = env_var_opt("LIVERY_OS_UNSET_TEST_VAR");
    assert!(!loader_path_exists("/nonexistent-livery-os-loader.so"));

    let overridden = detect_host_with(
        Some("toolroom"),
        "linux",
        "x86_64",
        |k| (k == "TOOLROOM_HOST").then(|| "windows-arm64".to_owned()),
        |_| true,
    )
    .unwrap();
    assert_eq!(overridden, Host::WindowsArm64);

    let linux_glibc = detect_host_with(
        Some("toolroom"),
        "linux",
        "x86_64",
        |_| Some(String::new()),
        |p| p == "/lib64/ld-linux-x86-64.so.2",
    )
    .unwrap();
    assert_eq!(linux_glibc, Host::LinuxX64);

    let linux_musl = detect_host_with(None, "linux", "aarch64", |_| None, |_| false).unwrap();
    assert_eq!(linux_musl, Host::LinuxArm64Musl);

    let mac = detect_host_with(Some("   "), "macos", "aarch64", |_| None, |_| false).unwrap();
    assert_eq!(mac, Host::MacosArm64);

    assert_eq!(DirKind::Data.to_string(), "data");
    assert_eq!(DirKind::Cache.to_string(), "cache");
    assert_eq!(DirKind::Config.to_string(), "config");
    assert_eq!(DirLayout::Platform.to_string(), "platform");
    assert_eq!(DirLayout::Xdg.to_string(), "xdg");

    assert_eq!(
        expand_tilde_with("~", Some(Path::new("/Users/alice"))),
        PathBuf::from("/Users/alice")
    );
    assert_eq!(
        expand_tilde_with("~/custom", Some(Path::new("/Users/alice"))),
        PathBuf::from("/Users/alice/custom")
    );
    assert_eq!(expand_tilde_with("~", None), PathBuf::from("~"));

    let over = user_dir_with(
        Platform::Macos,
        DirKind::Data,
        DirLayout::Platform,
        "toolroom",
        "toolroom",
        |k| {
            [("HOME", "/Users/alice"), ("TOOLROOM_DATA_DIR", "~/tr-data")]
                .into_iter()
                .find(|(name, _)| *name == k)
                .map(|(_, val)| val.to_owned())
        },
    )
    .unwrap();
    assert_eq!(over, PathBuf::from("/Users/alice/tr-data"));

    let mac_data = user_dir_with(
        Platform::Macos,
        DirKind::Data,
        DirLayout::Platform,
        "toolroom",
        "toolroom",
        |k| (k == "HOME").then(|| "/Users/alice".to_owned()),
    )
    .unwrap();
    assert_eq!(
        mac_data,
        PathBuf::from("/Users/alice")
            .join("Library")
            .join("Application Support")
            .join("toolroom")
    );

    let mac_cache = user_dir_with(
        Platform::Macos,
        DirKind::Cache,
        DirLayout::Platform,
        "",
        "toolroom",
        |k| (k == "HOME").then(|| "/Users/alice".to_owned()),
    )
    .unwrap();
    assert_eq!(
        mac_cache,
        PathBuf::from("/Users/alice")
            .join("Library")
            .join("Caches")
            .join("toolroom")
    );

    let mac_cfg = user_dir_with(
        Platform::Macos,
        DirKind::Config,
        DirLayout::Platform,
        "",
        "toolroom",
        |k| (k == "HOME").then(|| "/Users/alice".to_owned()),
    )
    .unwrap();
    assert_eq!(
        mac_cfg,
        PathBuf::from("/Users/alice")
            .join("Library")
            .join("Application Support")
            .join("toolroom")
    );

    let win_local = user_dir_with(
        Platform::Windows,
        DirKind::Data,
        DirLayout::Platform,
        "toolroom",
        "toolroom",
        |k| (k == "LOCALAPPDATA").then(|| "C:\\Users\\alice\\AppData\\Local".to_owned()),
    )
    .unwrap();
    assert_eq!(
        win_local,
        PathBuf::from("C:\\Users\\alice\\AppData\\Local").join("toolroom")
    );

    let win_profile = user_dir_with(
        Platform::Windows,
        DirKind::Data,
        DirLayout::Platform,
        "",
        "toolroom",
        |k| (k == "USERPROFILE").then(|| "C:\\Users\\alice".to_owned()),
    )
    .unwrap();
    assert_eq!(
        win_profile,
        PathBuf::from("C:\\Users\\alice")
            .join("AppData")
            .join("Local")
            .join("toolroom")
    );

    let win_cache_env = user_dir_with(
        Platform::Windows,
        DirKind::Cache,
        DirLayout::Platform,
        "",
        "toolroom",
        |k| (k == "LOCALAPPDATA").then(|| "C:\\Users\\alice\\AppData\\Local".to_owned()),
    )
    .unwrap();
    assert_eq!(
        win_cache_env,
        PathBuf::from("C:\\Users\\alice\\AppData\\Local")
            .join("toolroom")
            .join("Cache")
    );

    let win_cache_home = user_dir_with(
        Platform::Windows,
        DirKind::Cache,
        DirLayout::Platform,
        "",
        "toolroom",
        |k| (k == "USERPROFILE").then(|| "C:\\Users\\alice".to_owned()),
    )
    .unwrap();
    assert_eq!(
        win_cache_home,
        PathBuf::from("C:\\Users\\alice")
            .join("AppData")
            .join("Local")
            .join("toolroom")
            .join("Cache")
    );

    let win_cfg_env = user_dir_with(
        Platform::Windows,
        DirKind::Config,
        DirLayout::Platform,
        "",
        "toolroom",
        |k| (k == "APPDATA").then(|| "C:\\Users\\alice\\AppData\\Roaming".to_owned()),
    )
    .unwrap();
    assert_eq!(
        win_cfg_env,
        PathBuf::from("C:\\Users\\alice\\AppData\\Roaming").join("toolroom")
    );

    let win_cfg_home = user_dir_with(
        Platform::Windows,
        DirKind::Config,
        DirLayout::Platform,
        "",
        "toolroom",
        |k| (k == "USERPROFILE").then(|| "C:\\Users\\alice".to_owned()),
    )
    .unwrap();
    assert_eq!(
        win_cfg_home,
        PathBuf::from("C:\\Users\\alice")
            .join("AppData")
            .join("Roaming")
            .join("toolroom")
    );

    let lin_xdg = user_dir_with(
        Platform::Linux,
        DirKind::Data,
        DirLayout::Platform,
        "toolroom",
        "toolroom",
        |k| {
            if k == "HOME" {
                Some("/home/alice".to_owned())
            } else if k == "XDG_DATA_HOME" {
                Some("~/xdg".to_owned())
            } else {
                None
            }
        },
    )
    .unwrap();
    assert_eq!(lin_xdg, PathBuf::from("/home/alice/xdg").join("toolroom"));

    let lin_def = user_dir_with(
        Platform::Linux,
        DirKind::Data,
        DirLayout::Platform,
        "toolroom",
        "toolroom",
        |k| (k == "HOME").then(|| "/home/alice".to_owned()),
    )
    .unwrap();
    assert_eq!(
        lin_def,
        PathBuf::from("/home/alice")
            .join(".local")
            .join("share")
            .join("toolroom")
    );

    for (plat, kind) in [
        (Platform::Linux, DirKind::Data),
        (Platform::Macos, DirKind::Data),
        (Platform::Windows, DirKind::Data),
        (Platform::Windows, DirKind::Cache),
        (Platform::Windows, DirKind::Config),
    ] {
        assert_eq!(
            user_dir_with(
                plat,
                kind,
                DirLayout::Platform,
                "toolroom",
                "toolroom",
                |_| None
            )
            .unwrap_err()
            .code(),
            "missing_home_dir"
        );
    }

    let xdg_override = user_dir_with(
        Platform::Macos,
        DirKind::Data,
        DirLayout::Xdg,
        "footman",
        "footman",
        |k| (k == "FOOTMAN_DATA_DIR").then(|| "/opt/fm-data".to_owned()),
    )
    .unwrap();
    assert_eq!(xdg_override, PathBuf::from("/opt/fm-data"));

    let xdg_env = user_dir_with(
        Platform::Windows,
        DirKind::Cache,
        DirLayout::Xdg,
        "footman",
        "footman",
        |k| (k == "XDG_CACHE_HOME").then(|| "/tmp/xdg-cache".to_owned()),
    )
    .unwrap();
    assert_eq!(xdg_env, PathBuf::from("/tmp/xdg-cache").join("footman"));

    let xdg_default = user_dir_with(
        Platform::Macos,
        DirKind::Config,
        DirLayout::Xdg,
        "",
        "footman",
        |k| (k == "HOME").then(|| "/Users/alice".to_owned()),
    )
    .unwrap();
    assert_eq!(
        xdg_default,
        PathBuf::from("/Users/alice")
            .join(".config")
            .join("footman")
    );

    assert_eq!(
        user_dir_with(
            Platform::Windows,
            DirKind::Data,
            DirLayout::Xdg,
            "footman",
            "footman",
            |_| Some("   ".to_owned()),
        )
        .unwrap_err()
        .code(),
        "missing_home_dir"
    );
    assert_eq!(
        user_dir_with(
            Platform::Linux,
            DirKind::Data,
            DirLayout::Xdg,
            "footman",
            "footman",
            |_| None,
        )
        .unwrap_err()
        .code(),
        "missing_home_dir"
    );

    let _ = user_dir(
        DirKind::Data,
        DirLayout::Platform,
        "LIVERY_OS_UNSET_TEST_PREFIX",
        "livery",
    );
    let _ = user_dir(
        DirKind::Cache,
        DirLayout::Xdg,
        "LIVERY_OS_UNSET_TEST_PREFIX",
        "livery",
    );
}

#[test]
fn background_qos_helpers_and_worker_thread() {
    assert!(check_errno_return(0).is_ok());
    assert!(check_errno_return(22).is_err());
    assert!(combine_linux_qos(0, io::Error::other("x"), -1).is_ok());
    assert!(combine_linux_qos(-1, io::Error::other("x"), 0).is_ok());
    assert!(combine_linux_qos(-1, io::Error::other("x"), -1).is_err());
    assert!(finish_qos_result(Ok(())).is_ok());
    assert_eq!(
        finish_qos_result(Err(io::Error::other("denied")))
            .unwrap_err()
            .code(),
        "io"
    );

    #[cfg(windows)]
    {
        assert!(qos::check_win_bool(1, io::Error::other("ok")).is_ok());
        assert!(qos::check_win_bool(0, io::Error::other("fail")).is_err());
    }

    let handle = thread::spawn(|| {
        #[cfg(windows)]
        let prev = {
            use windows_sys::Win32::System::Threading::{GetCurrentProcess, GetPriorityClass};
            // SAFETY: `GetCurrentProcess()` returns the valid current process pseudo-handle.
            #[expect(unsafe_code)]
            unsafe {
                GetPriorityClass(GetCurrentProcess())
            }
        };

        let res = set_background_qos();

        #[cfg(windows)]
        {
            use windows_sys::Win32::System::Threading::{GetCurrentProcess, SetPriorityClass};
            // SAFETY: Restores the previously queried priority class on the current process.
            #[expect(unsafe_code)]
            unsafe {
                let _ = SetPriorityClass(GetCurrentProcess(), prev);
            }
        }

        res
    });
    handle.join().unwrap().unwrap();
}

#[cfg(unix)]
fn create_test_file_symlink(target: &Path, link: &Path) -> bool {
    std::os::unix::fs::symlink(target, link).unwrap();
    true
}

#[cfg(windows)]
fn create_test_file_symlink(target: &Path, link: &Path) -> bool {
    std::os::windows::fs::symlink_file(target, link).is_ok()
}

#[cfg(unix)]
fn create_test_dir_symlink(target: &Path, link: &Path) -> bool {
    std::os::unix::fs::symlink(target, link).unwrap();
    true
}

#[cfg(windows)]
fn create_test_dir_symlink(target: &Path, link: &Path) -> bool {
    std::os::windows::fs::symlink_dir(target, link).is_ok()
}

#[test]
fn replacing_a_read_only_file_works_and_leaves_its_other_links_sealed() {
    let dir = TempDir::new("replace-readonly");
    let sealed = dir.path().join("sealed.bin");
    let other = dir.path().join("other.bin");
    fs::write(&sealed, b"old").unwrap();
    fs::hard_link(&sealed, &other).unwrap();
    seal_readonly(&sealed).unwrap();
    let read_only = |path: &Path| fs::metadata(path).unwrap().permissions().readonly();

    // A replacement that fails leaves the target as it was.
    let missing = dir.path().join("missing");
    assert_eq!(
        replace_atomic(&missing, &sealed).unwrap_err().code(),
        "io_pair"
    );
    assert_eq!(fs::read(&sealed).unwrap(), b"old");
    assert!(read_only(&sealed) && read_only(&other));

    // The new file keeps the old one's permissions; the other link keeps everything.
    atomic_write(&sealed, b"new", Durability::Os).unwrap();
    assert_eq!(fs::read(&sealed).unwrap(), b"new");
    assert_eq!(fs::read(&other).unwrap(), b"old");
    assert!(read_only(&sealed) && read_only(&other));

    // A file with no other link.
    remove_sealed_all(&other).unwrap();
    assert!(replace_atomic(&missing, &sealed).is_err());
    assert!(read_only(&sealed));
    atomic_write(&sealed, b"newer", Durability::Os).unwrap();
    assert_eq!(fs::read(&sealed).unwrap(), b"newer");
    assert!(read_only(&sealed));
}

#[test]
fn seal_readonly_and_remove_sealed_all_preserve_hardlinks_and_clean_trees() {
    assert_eq!(sealed_posix_file_mode(0o644), 0o444);
    assert_eq!(sealed_posix_file_mode(0o755), 0o555);
    assert_eq!(sealed_posix_file_mode(0o700), 0o555);
    assert_eq!(unsealed_posix_dir_mode(0o555), 0o755);
    assert_eq!(unsealed_posix_dir_mode(0o500), 0o700);

    let dir = TempDir::new("seal");

    // Missing path is a no-op for `remove_sealed_all` and an error for `seal_readonly`.
    remove_sealed_all(dir.path().join("does-not-exist")).unwrap();
    assert_eq!(
        seal_readonly(dir.path().join("does-not-exist"))
            .unwrap_err()
            .code(),
        "io"
    );

    // Standalone regular and executable files.
    let standalone = dir.path().join("plain.txt");
    fs::write(&standalone, b"sealed-data").unwrap();
    seal_readonly(&standalone).unwrap();
    assert!(fs::metadata(&standalone).unwrap().permissions().readonly());
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let changed = || {
            let meta = fs::metadata(&standalone).unwrap();
            (meta.ctime(), meta.ctime_nsec())
        };
        let before = changed();
        thread::sleep(Duration::from_millis(20));
        seal_readonly(&standalone).unwrap();
        assert_eq!(changed(), before, "sealing a sealed file must not touch it");
    }
    // Sealing an already-sealed file is idempotent.
    seal_readonly(&standalone).unwrap();
    remove_sealed_all(&standalone).unwrap();
    assert!(!standalone.exists());

    // Store blob hardlinked into a sealed view directory: tearing down the view must
    // leave the store blob intact and still sealed read-only (`#2429`).
    let store_blob = dir.path().join("store-blob.bin");
    fs::write(&store_blob, b"immutable-store-object").unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&store_blob, fs::Permissions::from_mode(0o755)).unwrap();
    }
    seal_readonly(&store_blob).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            fs::metadata(&store_blob).unwrap().permissions().mode() & 0o777,
            0o555
        );
    }

    let view = dir.path().join("tool-view");
    let nested = view.join("bin").join("sub");
    fs::create_dir_all(&nested).unwrap();
    fs::hard_link(&store_blob, nested.join("tool")).unwrap();
    fs::write(view.join("manifest.json"), b"{}").unwrap();

    let ext_target = dir.path().join("external-target.txt");
    fs::write(&ext_target, b"keep-me").unwrap();
    let ext_dir = dir.path().join("external-dir");
    fs::create_dir_all(&ext_dir).unwrap();
    fs::write(ext_dir.join("survive.txt"), b"untouched").unwrap();

    let file_link = view.join("ext-file-link");
    let _ = create_test_file_symlink(&ext_target, &file_link);
    let dir_link = view.join("ext-dir-link");
    let _ = create_test_dir_symlink(&ext_dir, &dir_link);

    // Sealing a symlink directly is a no-op and never modifies its target.
    #[cfg(unix)]
    seal_readonly(&file_link).unwrap();

    seal_readonly(&view).unwrap();
    // Sealing an already-sealed directory tree on Windows/Unix is idempotent.
    #[cfg(windows)]
    seal_readonly(&view).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            fs::metadata(&view).unwrap().permissions().mode() & 0o777,
            0o555
        );
        assert_eq!(
            fs::metadata(&nested).unwrap().permissions().mode() & 0o777,
            0o555
        );
        assert_eq!(
            fs::metadata(view.join("manifest.json"))
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o444
        );
    }

    // Standalone root symlink removal (including dangling symlinks).
    #[cfg(unix)]
    {
        let root_link = dir.path().join("dangling-link");
        std::os::unix::fs::symlink(dir.path().join("missing-target"), &root_link).unwrap();
        remove_sealed_all(&root_link).unwrap();
        assert!(fs::symlink_metadata(&root_link).is_err());

        let root_dir_link = dir.path().join("root-dir-link");
        std::os::unix::fs::symlink(&ext_dir, &root_dir_link).unwrap();
        remove_sealed_all(&root_dir_link).unwrap();
        assert!(fs::symlink_metadata(&root_dir_link).is_err());
    }
    #[cfg(windows)]
    {
        let root_link = dir.path().join("dangling-link");
        if create_test_file_symlink(&dir.path().join("missing-target"), &root_link) {
            seal_readonly(&root_link).unwrap();
            remove_sealed_all(&root_link).unwrap();
        }
        let root_dir_link = dir.path().join("root-dir-link");
        if create_test_dir_symlink(&ext_dir, &root_dir_link) {
            remove_sealed_all(&root_dir_link).unwrap();
        }
    }

    remove_sealed_all(&view).unwrap();
    assert!(!view.exists());
    // External symlink targets and shared store blob remain untouched and sealed.
    assert_eq!(fs::read(&ext_target).unwrap(), b"keep-me");
    assert_eq!(fs::read(ext_dir.join("survive.txt")).unwrap(), b"untouched");
    assert_eq!(fs::read(&store_blob).unwrap(), b"immutable-store-object");
    assert!(fs::metadata(&store_blob).unwrap().permissions().readonly());
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            fs::metadata(&store_blob).unwrap().permissions().mode() & 0o777,
            0o555
        );
    }

    // `AtomicDir` drop and `commit_replace` tear down sealed staging and replaced dirs cleanly.
    let sealed_stage_path: PathBuf;
    {
        let ad = AtomicDir::new(dir.path().join("aborted-sealed"), Durability::Os).unwrap();
        sealed_stage_path = ad.staging_path().to_path_buf();
        fs::write(sealed_stage_path.join("ro.txt"), b"x").unwrap();
        seal_readonly(&sealed_stage_path).unwrap();
    }
    assert!(!sealed_stage_path.exists());

    let live_sealed = dir.path().join("live-sealed");
    let ad1 = AtomicDir::new(&live_sealed, Durability::Os).unwrap();
    fs::write(ad1.staging_path().join("gen.txt"), b"1").unwrap();
    ad1.commit_new().unwrap();
    seal_readonly(&live_sealed).unwrap();

    let ad2 = AtomicDir::new(&live_sealed, Durability::Os).unwrap();
    fs::write(ad2.staging_path().join("gen.txt"), b"2").unwrap();
    ad2.commit_replace().unwrap();
    assert_eq!(fs::read(live_sealed.join("gen.txt")).unwrap(), b"2");

    // Internal helper error and race branches.
    assert!(
        classify_optional_lstat(
            Err(io::Error::new(io::ErrorKind::NotFound, "gone")),
            "lstat",
            Path::new("x"),
        )
        .unwrap()
        .is_none()
    );
    assert_eq!(
        classify_optional_lstat(
            Err(io::Error::new(io::ErrorKind::PermissionDenied, "denied")),
            "lstat",
            Path::new("x"),
        )
        .unwrap_err()
        .code(),
        "io"
    );
    let mut stack: Vec<TeardownFrame> = Vec::new();
    process_teardown_child(
        PathBuf::from("vanished"),
        Err(io::Error::new(io::ErrorKind::NotFound, "vanished")),
        &mut stack,
    )
    .unwrap();
    assert!(stack.is_empty());

    finish_rmdir_result(Path::new("d"), Ok(())).unwrap();
    finish_rmdir_result(
        Path::new("d"),
        Err(io::Error::new(io::ErrorKind::NotFound, "gone")),
    )
    .unwrap();
    assert_eq!(
        finish_rmdir_result(
            Path::new("d"),
            Err(io::Error::new(io::ErrorKind::PermissionDenied, "busy")),
        )
        .unwrap_err()
        .code(),
        "io"
    );
}

#[test]
fn four_tier_clone_file_clone_tree_and_capability_cache() {
    assert!(MadeRung::Clone < MadeRung::Hardlink);
    assert!(MadeRung::Hardlink < MadeRung::Copy);
    assert_eq!(MadeRung::Clone.as_str(), "clone");
    assert_eq!(MadeRung::Hardlink.as_str(), "hardlink");
    assert_eq!(MadeRung::Copy.as_str(), "copy");
    assert_eq!(MadeRung::Clone.to_string(), "clone");
    assert_eq!(MadeRung::Hardlink.to_string(), "hardlink");
    assert_eq!(MadeRung::Copy.to_string(), "copy");

    assert_eq!(CloneMode::default(), CloneMode::Writable);
    assert_eq!(CloneMode::ReadOnly.as_str(), "readonly");
    assert_eq!(
        CloneMode::ReadOnlyExecutable.as_str(),
        "readonly_executable"
    );
    assert_eq!(CloneMode::Writable.as_str(), "writable");
    assert_eq!(CloneMode::ReadOnly.to_string(), "readonly");
    assert_eq!(
        CloneMode::ReadOnlyExecutable.to_string(),
        "readonly_executable"
    );
    assert_eq!(CloneMode::Writable.to_string(), "writable");

    assert!(CloneMode::ReadOnly.allows_hardlink_on(false));
    assert!(CloneMode::ReadOnly.allows_hardlink_on(true));
    assert!(!CloneMode::ReadOnlyExecutable.allows_hardlink_on(false));
    assert!(CloneMode::ReadOnlyExecutable.allows_hardlink_on(true));
    assert!(!CloneMode::Writable.allows_hardlink_on(false));
    assert!(!CloneMode::Writable.allows_hardlink_on(true));
    assert_eq!(
        CloneMode::ReadOnlyExecutable.allows_hardlink(),
        cfg!(windows)
    );
    assert!(CloneMode::Writable.is_writable());
    assert!(!CloneMode::ReadOnly.is_writable());
    assert!(!CloneMode::ReadOnlyExecutable.is_writable());

    // `CloneCache` sentinel `0`, duplicate insertion, probe-window saturation, and eviction.
    let cache = CloneCache::default();
    assert!(!cache.is_unsupported(0));
    cache.mark_unsupported(0);
    assert!(cache.is_unsupported(0));
    assert!(!cache.is_unsupported(42));
    cache.mark_unsupported(42);
    cache.mark_unsupported(42);
    assert!(cache.is_unsupported(42));

    // Inserting 320 distinct IDs into 64 slots (> 64 * 4) guarantees probe-window saturation.
    for dev in 1u64..=320 {
        cache.mark_unsupported(dev);
    }
    assert!((1u64..=640).any(|probe| !cache.is_unsupported(probe)));

    // Cluster alignment and ReFS chunked extent duplication helpers.
    assert_eq!(align_up_cluster(0, 4096), 0);
    assert_eq!(align_up_cluster(1, 0), 4096);
    assert_eq!(align_up_cluster(1, 3000), 4096);
    assert_eq!(align_up_cluster(4097, 4096), 8192);
    assert_eq!(align_up_cluster(u64::MAX, 4096), (i64::MAX as u64) & !4095);
    assert_eq!(
        align_up_cluster((i64::MAX as u64) - 1, 4096),
        (i64::MAX as u64) & !4095
    );

    let run_dup = |src_len: u64| {
        let mut lens = Vec::new();
        let mut spans = Vec::new();
        duplicate_extents_chunks(
            src_len,
            4096,
            8192,
            |l| {
                lens.push(l);
                Ok(())
            },
            |off, len| {
                spans.push((off, len));
                Ok(())
            },
        )
        .unwrap();
        (lens, spans)
    };

    assert_eq!(run_dup(0), (vec![], vec![(0, 0)]));
    assert_eq!(
        run_dup(10_000),
        (vec![12_288, 10_000], vec![(0, 8192), (8192, 4096)])
    );
    assert_eq!(run_dup(8192), (vec![8192], vec![(0, 8192)]));

    assert!(!is_posix_cow_unsupported_errno(None));
    #[cfg(target_os = "macos")]
    assert!(!is_posix_cow_unsupported_errno(Some(libc::EINVAL)));
    #[cfg(all(unix, not(target_os = "macos")))]
    assert!(is_posix_cow_unsupported_errno(Some(libc::EINVAL)));
    #[cfg(unix)]
    assert!(is_posix_cow_unsupported_errno(Some(libc::EXDEV)));
    #[cfg(not(unix))]
    assert!(is_posix_cow_unsupported_errno(Some(18)));
    assert!(is_windows_cow_unsupported_code(Some(1)));
    assert!(is_windows_cow_unsupported_code(Some(50)));
    assert!(!is_windows_cow_unsupported_code(Some(5)));
    assert!(!is_windows_cow_unsupported_code(None));

    assert!(bytes_to_cstring(b"valid").is_ok());
    assert_eq!(
        bytes_to_cstring(b"bad\0path").unwrap_err().kind(),
        io::ErrorKind::InvalidInput
    );
    assert!(check_zero_syscall(0, io::Error::other("unused")).is_ok());
    assert!(check_zero_syscall(-1, io::Error::other("boom")).is_err());

    let dir = TempDir::new("clone");
    let helper_cache = CloneCache::new();
    assert!(
        finish_cow_attempt(
            Ok(()),
            Path::new("d"),
            Some(77),
            is_windows_cow_unsupported_code,
            &helper_cache,
        )
        .unwrap()
    );
    assert_eq!(
        finish_cow_attempt(
            Err(io::Error::new(io::ErrorKind::AlreadyExists, "dup")),
            Path::new("d"),
            Some(77),
            is_windows_cow_unsupported_code,
            &helper_cache,
        )
        .unwrap_err()
        .code(),
        "destination_exists"
    );
    assert!(
        !finish_cow_attempt(
            Err(io::Error::from_raw_os_error(1)),
            Path::new("d"),
            Some(77),
            is_windows_cow_unsupported_code,
            &helper_cache,
        )
        .unwrap()
    );
    assert!(helper_cache.is_unsupported(77));
    assert!(
        !finish_cow_attempt(
            Err(io::Error::other("transient")),
            Path::new("d"),
            None,
            is_windows_cow_unsupported_code,
            &helper_cache,
        )
        .unwrap()
    );

    let staged_ok = dir.path().join("staged-ok.bin");
    fs::write(&staged_ok, b"ok").unwrap();
    let perms = fs::metadata(&staged_ok).unwrap().permissions();
    cleanup_created_cow_dst(Ok(()), &staged_ok, Some(perms)).unwrap();
    cleanup_created_cow_dst(Ok(()), &staged_ok, None).unwrap();

    let staged_fail = dir.path().join("staged-fail.bin");
    fs::write(&staged_fail, b"partial").unwrap();
    assert!(
        cleanup_created_cow_dst(Err(io::Error::from_raw_os_error(50)), &staged_fail, None).is_err()
    );
    assert!(!staged_fail.exists());

    assert!(finish_hardlink_result(Path::new("d"), Ok(())).unwrap());
    assert_eq!(
        finish_hardlink_result(
            Path::new("d"),
            Err(io::Error::new(io::ErrorKind::AlreadyExists, "exists")),
        )
        .unwrap_err()
        .code(),
        "destination_exists"
    );
    assert!(!finish_hardlink_result(Path::new("d"), Err(io::Error::other("xdev"))).unwrap());
    ensure_copy_created(true, Path::new("d")).unwrap();
    assert_eq!(
        ensure_copy_created(false, Path::new("d"))
            .unwrap_err()
            .code(),
        "destination_exists"
    );

    // Live `clone_file` across every rung + multi-chunk (>64 KiB) staged copy.
    let src_blob = dir.path().join("blob.bin");
    let large_payload: Vec<u8> = (0..(150 * 1024)).map(|i| (i % 251) as u8).collect();
    fs::write(&src_blob, &large_payload).unwrap();

    let dst_auto = dir.path().join("out").join("auto.bin");
    let rung_auto = clone_file(&src_blob, &dst_auto, CloneMode::ReadOnly).unwrap();
    assert!(matches!(
        rung_auto,
        MadeRung::Clone | MadeRung::Hardlink | MadeRung::Copy
    ));
    assert_eq!(fs::read(&dst_auto).unwrap(), large_payload);

    assert_eq!(
        clone_file(&src_blob, &dst_auto, CloneMode::ReadOnly)
            .unwrap_err()
            .code(),
        "destination_exists"
    );

    let clean_cache = CloneCache::new();

    // Explicit `Hardlink` rung (`try_clone = false` + `CloneMode::ReadOnly`).
    let dst_hl = dir.path().join("hardlink.bin");
    let rung_hl =
        clone_file_with_cache(&src_blob, &dst_hl, CloneMode::ReadOnly, false, &clean_cache)
            .unwrap();
    assert_eq!(rung_hl, MadeRung::Hardlink);
    assert_eq!(fs::read(&dst_hl).unwrap(), large_payload);

    // Explicit `Copy` rung (`try_clone = false` + `CloneMode::Writable`), verifying
    // mutations to destination never corrupt `src_blob`.
    let dst_cp = dir.path().join("copy.bin");
    let rung_cp =
        clone_file_with_cache(&src_blob, &dst_cp, CloneMode::Writable, false, &clean_cache)
            .unwrap();
    assert_eq!(rung_cp, MadeRung::Copy);
    assert_eq!(fs::read(&dst_cp).unwrap(), large_payload);
    fs::write(&dst_cp, b"mutated").unwrap();
    assert_eq!(fs::read(&src_blob).unwrap().len(), large_payload.len());

    // Pre-populated `CloneCache` skipping CoW and degrading cleanly to `Hardlink` / `Copy`.
    let poison_cache = CloneCache::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        poison_cache.mark_unsupported(fs::metadata(&src_blob).unwrap().dev());
    }
    let poisoned_dst = dir.path().join("poisoned-fallback.bin");
    let poisoned_rung = clone_file_with_cache(
        &src_blob,
        &poisoned_dst,
        CloneMode::Writable,
        true,
        &poison_cache,
    )
    .unwrap();
    assert_eq!(poisoned_rung, MadeRung::Copy);

    // `clone_tree`: single-file delegation, whole-tree CoW, staged tree walk with nested
    // subdirs + symlinks + empty directory, and error cases.
    let single_dst = dir.path().join("tree-single.bin");
    let _ = clone_tree(&src_blob, &single_dst, CloneMode::Writable).unwrap();
    assert_eq!(fs::read(&single_dst).unwrap(), large_payload);

    assert_eq!(
        clone_tree(&src_blob, &single_dst, CloneMode::Writable)
            .unwrap_err()
            .code(),
        "destination_exists"
    );

    let src_tree = dir.path().join("pkg-src");
    fs::create_dir_all(src_tree.join("bin")).unwrap();
    fs::create_dir_all(src_tree.join("empty-sub")).unwrap();
    fs::write(src_tree.join("bin").join("app"), b"binary-1").unwrap();
    fs::write(src_tree.join("README.txt"), b"readme-2").unwrap();
    let _ = create_test_file_symlink(Path::new("README.txt"), &src_tree.join("doc-link"));
    let _ = create_test_dir_symlink(Path::new("bin"), &src_tree.join("bin-link"));

    let tree_auto = dir.path().join("pkg-auto");
    let tree_rung = clone_tree(&src_tree, &tree_auto, CloneMode::Writable).unwrap();
    assert!(matches!(tree_rung, MadeRung::Clone | MadeRung::Copy));
    assert_eq!(
        fs::read(tree_auto.join("bin").join("app")).unwrap(),
        b"binary-1"
    );

    let tree_ro = dir.path().join("pkg-ro-cow");
    let _ = clone_tree(&src_tree, &tree_ro, CloneMode::ReadOnly).unwrap();
    let tree_ro_exec = dir.path().join("pkg-ro-exec-cow");
    let _ = clone_tree(&src_tree, &tree_ro_exec, CloneMode::ReadOnlyExecutable).unwrap();

    // Force the staged `AtomicDir` tree walk on every OS (including macOS APFS).
    let tree_staged = dir.path().join("pkg-staged");
    let staged_rung = clone_tree_with_cache(
        &src_tree,
        &tree_staged,
        CloneMode::Writable,
        false,
        &clean_cache,
    )
    .unwrap();
    assert_eq!(staged_rung, MadeRung::Copy);
    assert_eq!(
        fs::read(tree_staged.join("README.txt")).unwrap(),
        b"readme-2"
    );
    assert!(tree_staged.join("empty-sub").is_dir());

    let empty_src = dir.path().join("empty-root");
    fs::create_dir_all(&empty_src).unwrap();
    let empty_dst = dir.path().join("empty-cloned");
    let empty_rung = clone_tree_with_cache(
        &empty_src,
        &empty_dst,
        CloneMode::ReadOnly,
        false,
        &clean_cache,
    )
    .unwrap();
    assert_eq!(empty_rung, MadeRung::Copy);
    assert!(empty_dst.is_dir());

    // Symlink source consistency across all three rungs (`Clone`, `Hardlink`, `Copy`).
    #[cfg(unix)]
    {
        let link_src = dir.path().join("blob-symlink.bin");
        std::os::unix::fs::symlink(&src_blob, &link_src).unwrap();
        for (idx, (mode, try_cow)) in [
            (CloneMode::ReadOnly, true),
            (CloneMode::ReadOnly, false),
            (CloneMode::Writable, false),
        ]
        .into_iter()
        .enumerate()
        {
            let out = dir.path().join(format!("from-symlink-{idx}.bin"));
            let _ = clone_file_with_cache(&link_src, &out, mode, try_cow, &clean_cache).unwrap();
            assert!(!fs::symlink_metadata(&out).unwrap().file_type().is_symlink());
            assert_eq!(fs::read(&out).unwrap(), large_payload);
        }
    }

    // `CloneMode::Writable` and `CloneMode::ReadOnlyExecutable` on a sealed `0o444` file.
    let sealed_file = dir.path().join("sealed-source.bin");
    fs::write(&sealed_file, b"immutable-v1").unwrap();
    seal_readonly(&sealed_file).unwrap();

    let ro_exec_cow = dir.path().join("ro-exec-cow.bin");
    let _ = clone_file(&sealed_file, &ro_exec_cow, CloneMode::ReadOnlyExecutable).unwrap();
    let ro_exec_walk = dir.path().join("ro-exec-walk.bin");
    let exec_walk_rung = clone_file_with_cache(
        &sealed_file,
        &ro_exec_walk,
        CloneMode::ReadOnlyExecutable,
        false,
        &clean_cache,
    )
    .unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        // On Unix, `ReadOnlyExecutable` skips hardlinks, sets `0o555`, and leaves the
        // shared `0o444` store object untouched.
        assert_eq!(exec_walk_rung, MadeRung::Copy);
        assert_eq!(
            fs::metadata(&ro_exec_cow).unwrap().permissions().mode() & 0o777,
            0o555
        );
        assert_eq!(
            fs::metadata(&ro_exec_walk).unwrap().permissions().mode() & 0o777,
            0o555
        );
        assert_eq!(
            fs::metadata(&sealed_file).unwrap().permissions().mode() & 0o777,
            0o444
        );
    }
    #[cfg(windows)]
    assert_eq!(exec_walk_rung, MadeRung::Hardlink);

    let writable_cow = dir.path().join("writable-from-sealed-cow.bin");
    let _ = clone_file(&sealed_file, &writable_cow, CloneMode::Writable).unwrap();
    fs::write(&writable_cow, b"mutated-cow").unwrap();
    assert_eq!(fs::read(&sealed_file).unwrap(), b"immutable-v1");

    let writable_cp = dir.path().join("writable-from-sealed-cp.bin");
    let _ = clone_file_with_cache(
        &sealed_file,
        &writable_cp,
        CloneMode::Writable,
        false,
        &clean_cache,
    )
    .unwrap();
    fs::write(&writable_cp, b"mutated-cp").unwrap();

    let sealed_meta = fs::metadata(&sealed_file).unwrap();
    apply_cloned_file_permissions(&writable_cp, &sealed_meta, CloneMode::ReadOnly, false).unwrap();
    apply_cloned_file_permissions(&writable_cp, &sealed_meta, CloneMode::Writable, false).unwrap();

    // `0o700` directory mode preservation across both whole-tree CoW and staged tree walk,
    // plus unsealing a sealed tree cloned with `CloneMode::Writable`.
    let priv_tree = dir.path().join("priv-tree");
    fs::create_dir_all(priv_tree.join("sub")).unwrap();
    fs::write(priv_tree.join("sub").join("data.txt"), b"priv").unwrap();
    let _ = create_test_file_symlink(Path::new("data.txt"), &priv_tree.join("sub").join("ln"));
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&priv_tree, fs::Permissions::from_mode(0o700)).unwrap();
        fs::set_permissions(priv_tree.join("sub"), fs::Permissions::from_mode(0o700)).unwrap();
    }
    let priv_cow = dir.path().join("priv-cow");
    let _ = clone_tree(&priv_tree, &priv_cow, CloneMode::Writable).unwrap();
    let priv_walk = dir.path().join("priv-walk");
    let _ = clone_tree_with_cache(
        &priv_tree,
        &priv_walk,
        CloneMode::ReadOnly,
        false,
        &clean_cache,
    )
    .unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            fs::metadata(&priv_cow).unwrap().permissions().mode() & 0o777,
            0o700
        );
        assert_eq!(
            fs::metadata(&priv_walk).unwrap().permissions().mode() & 0o777,
            0o700
        );
    }

    seal_readonly(&priv_tree).unwrap();
    let unsealed_cow = dir.path().join("unsealed-from-sealed-tree");
    let _ = clone_tree(&priv_tree, &unsealed_cow, CloneMode::Writable).unwrap();
    fs::write(
        unsealed_cow.join("sub").join("data.txt"),
        b"writable-after-tree-clone",
    )
    .unwrap();
    let readonly_walk = dir.path().join("readonly-walk-from-sealed");
    let _ = clone_tree_with_cache(
        &priv_tree,
        &readonly_walk,
        CloneMode::ReadOnly,
        false,
        &clean_cache,
    )
    .unwrap();

    // `clone_tree` into itself fails with `invalid_path` without recursing or poisoning `CloneCache`.
    let self_clone_cache = CloneCache::new();
    let self_err = clone_tree_with_cache(
        &src_tree,
        &src_tree.join("inside").join("sub"),
        CloneMode::Writable,
        true,
        &self_clone_cache,
    )
    .unwrap_err();
    assert_eq!(self_err.code(), "invalid_path");
    assert!(!src_tree.join("inside").exists());
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        assert!(!self_clone_cache.is_unsupported(fs::metadata(&src_tree).unwrap().dev()));
    }

    // `resolve_nonexistent_path` relative, `.`, `..`, and root fallback branches.
    let rel_resolved = resolve_nonexistent_path(Path::new("./rel-a/../rel-b/leaf")).unwrap();
    assert!(rel_resolved.ends_with(Path::new("rel-b").join("leaf")));
    let root_fb = resolve_nonexistent_path_with(
        Path::new("rel/./x/../y"),
        || Ok(PathBuf::from("/virtual-root")),
        |_| Err(io::Error::new(io::ErrorKind::NotFound, "none")),
    )
    .unwrap();
    assert_eq!(root_fb, PathBuf::from("/virtual-root/rel/y"));

    // Direct coverage of `materialise_file_in_private_dir` across all 3 rungs.
    let blob_meta = fs::metadata(&src_blob).unwrap();
    #[cfg(unix)]
    let blob_dev = {
        use std::os::unix::fs::MetadataExt;
        Some(blob_meta.dev())
    };
    #[cfg(not(unix))]
    let blob_dev = None;
    let priv_stage = dir.path().join("private-fastpath");
    fs::create_dir_all(&priv_stage).unwrap();
    let _ = materialise_file_in_private_dir(
        &src_blob,
        &priv_stage.join("f-clone"),
        &blob_meta,
        &PrivateDirClone {
            mode: CloneMode::ReadOnly,
            try_clone: true,
            src_dev: blob_dev,
            same_dev: true,
            cache: &clean_cache,
        },
    )
    .unwrap();
    assert_eq!(
        materialise_file_in_private_dir(
            &src_blob,
            &priv_stage.join("f-hl"),
            &blob_meta,
            &PrivateDirClone {
                mode: CloneMode::ReadOnly,
                try_clone: false,
                src_dev: blob_dev,
                same_dev: true,
                cache: &clean_cache,
            },
        )
        .unwrap(),
        MadeRung::Hardlink
    );
    assert_eq!(
        materialise_file_in_private_dir(
            &src_blob,
            &priv_stage.join("f-cp"),
            &blob_meta,
            &PrivateDirClone {
                mode: CloneMode::Writable,
                try_clone: false,
                src_dev: blob_dev,
                same_dev: true,
                cache: &clean_cache,
            },
        )
        .unwrap(),
        MadeRung::Copy
    );

    // Direct coverage of `cluster_size_from_win32` and `stage_and_publish_cow_file`.
    assert_eq!(cluster_size_from_win32(0, 1, 8, 512), 4096);
    assert_eq!(cluster_size_from_win32(1, 0, 8, 512), 4096);
    assert_eq!(cluster_size_from_win32(1, 1, 0, 512), 4096);
    assert_eq!(cluster_size_from_win32(1, 1, 3, 512), 4096);
    assert_eq!(cluster_size_from_win32(1, 1, 128, 512), 65_536);
    #[cfg(windows)]
    assert_eq!(
        query_volume_cluster_size(Path::new("\\\\?\\InvalidVolume:\\nope")),
        4096
    );

    let stage_cache = CloneCache::new();
    let cow_ok_dst = dir.path().join("staged-cow-ok.bin");
    assert!(
        stage_and_publish_cow_file(
            &cow_ok_dst,
            &sealed_meta,
            CloneMode::Writable,
            Some(77),
            is_windows_cow_unsupported_code,
            &stage_cache,
            |_st, mut f| f.write_all(b"cow-staged"),
        )
        .unwrap()
    );
    assert_eq!(fs::read(&cow_ok_dst).unwrap(), b"cow-staged");

    let cow_unsup_dst = dir.path().join("staged-cow-unsup.bin");
    assert!(
        !stage_and_publish_cow_file(
            &cow_unsup_dst,
            &sealed_meta,
            CloneMode::ReadOnly,
            Some(88),
            is_windows_cow_unsupported_code,
            &stage_cache,
            |_st, _f| Err(io::Error::from_raw_os_error(1)),
        )
        .unwrap()
    );
    assert!(stage_cache.is_unsupported(88));

    let cow_chmod_fail_dst = dir.path().join("staged-cow-chmod-fail.bin");
    assert_eq!(
        stage_and_publish_cow_file(
            &cow_chmod_fail_dst,
            &sealed_meta,
            CloneMode::Writable,
            Some(99),
            is_windows_cow_unsupported_code,
            &stage_cache,
            |st, f| {
                drop(f);
                fs::remove_file(st)?;
                Ok(())
            },
        )
        .unwrap_err()
        .code(),
        "io"
    );
    assert_eq!(
        stage_and_publish_cow_file(
            Path::new("/"),
            &sealed_meta,
            CloneMode::ReadOnly,
            None,
            is_windows_cow_unsupported_code,
            &stage_cache,
            |_st, _f| Ok(()),
        )
        .unwrap_err()
        .code(),
        "invalid_path"
    );
    assert_eq!(
        stage_and_publish_cow_file(
            &dir.path().join("missing-cow-parent").join("leaf.bin"),
            &sealed_meta,
            CloneMode::ReadOnly,
            None,
            is_windows_cow_unsupported_code,
            &stage_cache,
            |_st, _f| Ok(()),
        )
        .unwrap_err()
        .code(),
        "io"
    );
}

#[test]
fn process_liveness_start_time_parser_and_token_lockfile_recovery() {
    assert_eq!(valid_posix_pid(0), None);
    assert_eq!(valid_posix_pid(1), Some(1));
    assert_eq!(valid_posix_pid(i32::MAX as u32), Some(i32::MAX));
    assert_eq!(valid_posix_pid((i32::MAX as u32) + 1), None);
    assert_eq!(valid_posix_pid(u32::MAX), None);

    assert_eq!(parse_u64_decimal(b""), None);
    assert_eq!(parse_u64_decimal(b"12x"), None);
    assert_eq!(parse_u64_decimal(b"99999999999999999999999999999"), None);
    assert_eq!(parse_u64_decimal(b"18446744073709551616"), None);
    assert_eq!(parse_u64_decimal(b"0"), Some(0));
    assert_eq!(parse_u64_decimal(b"987654321"), Some(987_654_321));

    // Linux `/proc/<pid>/stat` parser with adversarial `(comm)` containing spaces and `)`.
    let normal_stat =
        "1234 (cargo) S 1 1234 1234 0 -1 4194304 10 0 0 0 5 2 0 0 20 0 4 0 778899 1000 200\n";
    assert_eq!(parse_linux_proc_stat_start_time(normal_stat), Some(778_899));

    let evil_stat =
        "42 (we (ir) d ) name) Z 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 554433\r\n";
    assert_eq!(
        live_start_from_linux_proc_stat(normal_stat.as_bytes()),
        Some(778_899)
    );
    assert_eq!(live_start_from_linux_proc_stat(evil_stat.as_bytes()), None);
    let dead_stat = "42 (dead) X 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 554433\n";
    assert_eq!(live_start_from_linux_proc_stat(dead_stat.as_bytes()), None);
    assert_eq!(live_start_from_linux_proc_stat(b"malformed"), None);
    assert_eq!(
        parse_linux_proc_stat_bytes(evil_stat.as_bytes()),
        Some((b'Z', 554_433))
    );

    for bad in [
        "",
        "no-parens",
        "12(nospace) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 99",
        "0 (zero) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 99",
        "12 (unclosed S 1 2",
        "12 (tight)S 1 2",
        "12 (end)",
        "12 (multistate) RUN 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 99",
        "12 (short) S 1 2 3\n",
        "12 (trailing-spaces) S 1 2   ",
        "12 (badstart) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 nope 0",
    ] {
        assert_eq!(parse_linux_proc_stat_start_time(bad), None);
    }

    // Platform liveness classification helpers (including macOS zombie `SZOMB = 5` & `0`-byte return).
    assert!(classify_posix_kill(0, None, 1, false));
    assert!(!classify_posix_kill(0, None, 1, true));
    assert!(classify_posix_kill(-1, Some(1), 1, false));
    assert!(!classify_posix_kill(-1, Some(3), 1, false));
    assert!(classify_macos_bsdinfo_status(Ok(2), 1));
    assert!(!classify_macos_bsdinfo_status(Ok(5), 1));
    assert!(classify_macos_bsdinfo_status(Err(Some(1)), 1));
    assert!(!classify_macos_bsdinfo_status(Err(Some(3)), 1));
    assert!(!classify_macos_bsdinfo_status(Err(None), 1));
    assert_eq!(macos_start_time_from_bsdinfo(5, 100, 200), None);
    assert_eq!(
        macos_start_time_from_bsdinfo(2, 100, 200),
        Some(100_000_200)
    );
    assert!(classify_win_open_null(Some(5)));
    assert!(!classify_win_open_null(Some(87)));
    assert!(!classify_win_open_null(None));
    assert!(classify_win_exit_code(0, 0));
    assert!(classify_win_exit_code(1, 259));
    assert!(!classify_win_exit_code(1, 0));
    assert_eq!(
        finish_win_times(1, 0x5678_9abc, 0x1234_0000),
        Some(0x1234_0000_5678_9abc)
    );
    assert_eq!(finish_win_times(0, 1, 1), None);

    // Live process probes for `0`, self, nonexistent PID, and a real exited-but-unreaped child.
    assert!(!process_alive(0));
    assert_eq!(process_start_time(0), None);
    let me = std::process::id();
    assert!(process_alive(me));
    let my_start = process_start_time(me);
    assert!(my_start.is_some());
    assert!(!process_alive(999_999_999));
    assert_eq!(process_start_time(999_999_999), None);

    #[cfg(unix)]
    {
        let mut child = std::process::Command::new("/bin/sh")
            .args(["-c", "exit 0"])
            .spawn()
            .unwrap();
        let cpid = child.id();
        let wait_start = std::time::Instant::now();
        while process_alive(cpid) && wait_start.elapsed() < Duration::from_secs(3) {
            thread::sleep(Duration::from_millis(5));
        }
        // Before `child.wait()`, `child` is an unreaped zombie; `process_alive` must be `false`.
        assert!(!process_alive(cpid));
        assert_eq!(process_start_time(cpid), None);
        let _ = child.wait().unwrap();
        assert!(!process_alive(cpid));
    }

    // `LIVERY-LOCK-1` encoding, buffer overflow checks, and malformed decoding checks.
    let mut small = [0u8; 8];
    assert_eq!(encode_lock_record_slice(0, None, 1, b"a", &mut small), None);
    assert_eq!(encode_lock_record_slice(1, None, 1, b"", &mut small), None);
    assert_eq!(
        encode_lock_record_slice(1, Some(9), 1, b"tok", &mut small),
        None
    );
    let mut tiny_num = [0u8; 19];
    assert_eq!(
        encode_lock_record_slice(123_456, Some(99), 0, b"tok", &mut tiny_num),
        None
    );

    let binary_tok = b"tok\0with\nnewlines=and=equals";
    let mut buf = [0u8; 256];
    let n1 = encode_lock_record_slice(77, Some(123_456), 0, binary_tok, &mut buf).unwrap();
    let d1 = decode_lock_record_slice(&buf[..n1]).unwrap();
    assert_eq!(d1.pid, 77);
    assert_eq!(d1.start_time, Some(123_456));
    assert_eq!(d1.at_ms, 0);
    assert_eq!(d1.token, binary_tok);

    let n2 = encode_lock_record_slice(77, None, 999, b"plain", &mut buf).unwrap();
    let d2 = decode_lock_record_slice(&buf[..n2]).unwrap();
    assert_eq!(d2.start_time, None);
    assert_eq!(d2.at_ms, 999);
    assert_eq!(d2.token, b"plain");

    for bad_lock in [
        &b"WRONG\n"[..],
        &b"WRONG-HEADER-14BYTES\n"[..],
        &b"LIVERY-LOCK-1\nno-newline"[..],
        &b"LIVERY-LOCK-1\npid=0\nstart=none\nat_ms=1\ntoken_len=1\ntoken=a\n"[..],
        &b"LIVERY-LOCK-1\npid=1\nstart=bad\nat_ms=1\ntoken_len=1\ntoken=a\n"[..],
        &b"LIVERY-LOCK-1\npid=1\nstart=none\nat_ms=x\ntoken_len=1\ntoken=a\n"[..],
        &b"LIVERY-LOCK-1\npid=1\nstart=none\nat_ms=1\ntoken_len=0\ntoken=\n"[..],
        &b"LIVERY-LOCK-1\npid=1\nstart=none\nat_ms=1\ntoken_len=999\ntoken=a\n"[..],
        &b"LIVERY-LOCK-1\npid=1\nstart=none\nat_ms=1\ntoken_len=3\ntoken=a\n"[..],
        &b"LIVERY-LOCK-1\npid=1\nstart=none\nat_ms=1\ntoken_len=1\ntoken=ab"[..],
    ] {
        assert!(decode_lock_record_slice(bad_lock).is_none());
    }

    // Token validation.
    assert_eq!(
        validate_lock_token(b"").unwrap_err().code(),
        "invalid_lock_token"
    );
    assert_eq!(
        validate_lock_token(&[b'x'; MAX_LOCK_TOKEN_LEN + 1])
            .unwrap_err()
            .code(),
        "invalid_lock_token"
    );

    // Live kernel `LockFile` acquire, contention timeout, `Duration::MAX` overflow safety,
    // unreadable/directory/symlink fast failure, and post-open inode-unlink race recovery.
    let dir = TempDir::new("lock");
    let lock_path = dir.path().join("locks").join("store.lock");
    let fast_opts = LockOptions {
        timeout: Duration::from_millis(25),
        initial_backoff: Duration::from_millis(2),
        max_backoff: Duration::from_millis(8),
    };

    let guard = LockFile::acquire(&lock_path, &LockOptions::default()).unwrap();
    assert_eq!(guard.path(), lock_path.as_path());
    assert_eq!(guard.token().len(), 32);
    let expected_token = guard.token().to_vec();

    // Contention against our live lock times out cleanly with `LockTimeout` (including zero timeout).
    let zero_opts = LockOptions {
        timeout: Duration::ZERO,
        initial_backoff: Duration::from_millis(1),
        max_backoff: Duration::from_millis(2),
    };
    assert_eq!(
        LockFile::acquire_with_token(&lock_path, b"zero", &zero_opts)
            .unwrap_err()
            .code(),
        "lock_timeout"
    );
    let timeout_err =
        LockFile::acquire_with_token(&lock_path, b"contender", &fast_opts).unwrap_err();
    assert_eq!(timeout_err.code(), "lock_timeout");
    assert!(guard.release().unwrap());
    // Kernel lockfile inode stays in place after `release()` with the diagnostic owner record
    // readable on every OS (including Windows, where `File::try_lock` holds a mandatory
    // byte-range lock until `release()`).
    assert!(lock_path.is_file());
    let diag = fs::read(&lock_path).unwrap();
    let parsed_diag = decode_lock_record_slice(&diag).unwrap();
    assert_eq!(parsed_diag.pid, me);
    assert_eq!(parsed_diag.token, expected_token.as_slice());

    // Dropping an unreleased `LockFile` unlocks its kernel lock automatically so the next
    // holder acquires immediately, and `Duration::MAX` timeout never panics.
    {
        let auto_guard = LockFile::acquire_with_token(
            &lock_path,
            b"drop-owner",
            &LockOptions {
                timeout: Duration::MAX,
                initial_backoff: Duration::from_millis(1),
                max_backoff: Duration::from_millis(5),
            },
        )
        .unwrap();
        assert_eq!(auto_guard.token(), b"drop-owner");
    }
    let after_drop = LockFile::acquire_with_token(&lock_path, b"after-drop", &zero_opts).unwrap();
    assert!(after_drop.release().unwrap());

    // Directory, mode-000 file, and symlink at `lock_path` fail immediately without spinning.
    let dir_lock = dir.path().join("is-a-directory.lock");
    fs::create_dir_all(&dir_lock).unwrap();
    let started_dir = std::time::Instant::now();
    assert_eq!(
        LockFile::acquire(&dir_lock, &LockOptions::default())
            .unwrap_err()
            .code(),
        "io"
    );
    assert!(started_dir.elapsed() < Duration::from_millis(500));

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode0_lock = dir.path().join("mode-000.lock");
        fs::write(&mode0_lock, b"").unwrap();
        fs::set_permissions(&mode0_lock, fs::Permissions::from_mode(0o000)).unwrap();
        let started_m0 = std::time::Instant::now();
        assert_eq!(
            LockFile::acquire(&mode0_lock, &LockOptions::default())
                .unwrap_err()
                .code(),
            "io"
        );
        assert!(started_m0.elapsed() < Duration::from_millis(500));
        fs::set_permissions(&mode0_lock, fs::Permissions::from_mode(0o600)).unwrap();

        let sym_lock = dir.path().join("symlink.lock");
        std::os::unix::fs::symlink(&lock_path, &sym_lock).unwrap();
        assert_eq!(
            LockFile::acquire(&sym_lock, &fast_opts).unwrap_err().code(),
            "io"
        );
    }

    // `compute_lock_sleep`, `classify_try_lock_err`, `locked_file_matches_path`, and
    // real post-open inode-unlink race recovery (both retry-and-succeed and deadline-expired).
    let now = std::time::Instant::now();
    assert_eq!(
        compute_lock_sleep(now, None, Duration::ZERO, 0, 1000, 5000),
        Err(Duration::ZERO)
    );
    assert!(compute_lock_sleep(now, None, Duration::MAX, 0, 1000, 5000).is_ok());
    assert!(
        compute_lock_sleep(
            now,
            Some(now + Duration::from_secs(5)),
            Duration::from_secs(5),
            0,
            1000,
            5000,
        )
        .is_ok()
    );
    assert!(compute_lock_sleep(now, Some(now), Duration::from_millis(10), 0, 1000, 5000).is_err());

    assert!(is_windows_sharing_violation_err(
        &io::Error::from_raw_os_error(32)
    ));
    assert!(is_windows_sharing_violation_err(
        &io::Error::from_raw_os_error(33)
    ));
    assert!(!is_windows_sharing_violation_err(
        &io::Error::from_raw_os_error(5)
    ));
    assert!(!is_windows_sharing_violation_err(&io::Error::other("perm")));

    classify_try_lock_err(fs::TryLockError::WouldBlock, &lock_path).unwrap();
    assert_eq!(
        classify_try_lock_err(
            fs::TryLockError::Error(io::Error::other("lock-io")),
            &lock_path,
        )
        .unwrap_err()
        .code(),
        "io"
    );

    let probe_path = dir.path().join("inode-probe.lock");
    let probe_file = open_lock_file_once(&probe_path).unwrap();
    assert!(locked_file_matches_path(&probe_file, &probe_path).unwrap());
    fs::remove_file(&probe_path).unwrap();
    assert!(!locked_file_matches_path(&probe_file, &probe_path).unwrap());
    assert_eq!(
        locked_file_matches_path(&probe_file, Path::new("invalid\0lock"))
            .unwrap_err()
            .code(),
        "io"
    );
    assert!(
        classify_lock_lstat(
            Err(io::Error::new(io::ErrorKind::PermissionDenied, "del")),
            &probe_path,
            true,
        )
        .unwrap()
        .is_none()
    );
    assert_eq!(
        classify_lock_lstat(
            Err(io::Error::new(io::ErrorKind::PermissionDenied, "denied")),
            &probe_path,
            false,
        )
        .unwrap_err()
        .code(),
        "io"
    );
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let blocked_dir = dir.path().join("blocked-lstat-dir");
        fs::create_dir_all(&blocked_dir).unwrap();
        let inside = blocked_dir.join("inner.lock");
        fs::write(&inside, b"").unwrap();
        fs::set_permissions(&blocked_dir, fs::Permissions::from_mode(0o000)).unwrap();
        assert_eq!(
            locked_file_matches_path(&probe_file, &inside)
                .unwrap_err()
                .code(),
            "io"
        );
        fs::set_permissions(&blocked_dir, fs::Permissions::from_mode(0o700)).unwrap();
    }
    drop(probe_file);

    let race_lock = dir.path().join("race-unlink.lock");
    let mut open_calls = 0usize;
    let raced_guard = acquire_kernel_lock_with(&race_lock, b"raced", &fast_opts, |p| {
        open_calls += 1;
        let f = open_lock_file_once(p)?;
        if open_calls == 1 {
            let _ = fs::remove_file(p);
        }
        Ok(f)
    })
    .unwrap();
    assert_eq!(open_calls, 2);
    assert!(raced_guard.release().unwrap());

    let race_timeout_err = acquire_kernel_lock_with(&race_lock, b"expired", &zero_opts, |p| {
        let f = open_lock_file_once(p)?;
        let _ = fs::remove_file(p);
        Ok(f)
    })
    .unwrap_err();
    assert_eq!(race_timeout_err.code(), "lock_timeout");
}

#[test]
fn utc_timestamp_golden_vectors_calendar_system_time_and_refusals() {
    use std::collections::HashSet;

    assert!(is_leap_year(0));
    assert!(is_leap_year(2000));
    assert!(is_leap_year(2024));
    assert!(!is_leap_year(1900));
    assert!(!is_leap_year(2026));
    assert_eq!(days_in_month(2000, 2), 29);
    assert_eq!(days_in_month(1900, 2), 28);
    assert_eq!(days_in_month(2026, 4), 30);
    assert_eq!(days_in_month(2026, 12), 31);
    assert_eq!(days_in_month(2026, 0), 0);
    assert_eq!(days_in_month(2026, 13), 0);

    let valid = [
        ("0000-01-01T00:00:00Z", MIN_UNIX_SECS, (0, 1, 1, 0, 0, 0)),
        (
            "0000-02-29T12:34:56Z",
            -62_162_076_304,
            (0, 2, 29, 12, 34, 56),
        ),
        ("1969-12-31T23:59:59Z", -1, (1969, 12, 31, 23, 59, 59)),
        ("1970-01-01T00:00:00Z", 0, (1970, 1, 1, 0, 0, 0)),
        (
            "2000-02-29T23:59:59Z",
            951_868_799,
            (2000, 2, 29, 23, 59, 59),
        ),
        (
            "2026-12-30T18:16:12Z",
            1_798_654_572,
            (2026, 12, 30, 18, 16, 12),
        ),
        (
            "9999-12-31T23:59:59Z",
            MAX_UNIX_SECS,
            (9999, 12, 31, 23, 59, 59),
        ),
    ];

    let mut parsed_list = Vec::new();
    let mut set = HashSet::new();
    for (text, secs, (y, m, d, hh, mm, ss)) in valid {
        let ts = UtcTimestamp::parse(text).unwrap();
        assert_eq!(ts, text.parse::<UtcTimestamp>().unwrap());
        assert_eq!(ts, UtcTimestamp::from_bytes(text.as_bytes()).unwrap());
        assert_eq!(ts, UtcTimestamp::from_unix_secs(secs).unwrap());
        assert_eq!(ts.to_unix_secs(), secs);
        assert_eq!((ts.year(), ts.month(), ts.day()), (y, m, d));
        assert_eq!((ts.hour(), ts.minute(), ts.second()), (hh, mm, ss));
        assert_eq!(ts.as_str(), text);
        assert_eq!(ts.to_string(), text);
        assert_eq!(format!("{ts:?}"), format!("UtcTimestamp({text:?})"));
        assert_eq!(ts.as_bytes().as_slice(), text.as_bytes());
        assert_eq!(&ts.into_bytes(), text.as_bytes());
        let s_ref: &str = ts.as_ref();
        let b_ref: &[u8] = ts.as_ref();
        let borrowed: &str = std::borrow::Borrow::borrow(&ts);
        assert_eq!(s_ref, text);
        assert_eq!(b_ref, text.as_bytes());
        assert_eq!(borrowed, text);
        set.insert(ts);
        parsed_list.push(ts);
    }
    assert_eq!(set.len(), valid.len());
    for pair in parsed_list.windows(2) {
        assert!(pair[0] < pair[1]);
        assert!(pair[0].to_unix_secs() < pair[1].to_unix_secs());
    }

    // `SystemTime` conversion across epoch, post-1970 subseconds, and pre-1970 subsecond floor.
    let st_post = std::time::UNIX_EPOCH + Duration::from_nanos(999_999_999);
    assert_eq!(
        UtcTimestamp::from_system_time(st_post).unwrap(),
        UtcTimestamp::UNIX_EPOCH
    );
    // Windows `SystemTime` has 100ns (`FILETIME`) tick resolution, so test 100ns on
    // `SystemTime` and 1ns directly on `system_time_delta_to_unix_secs`.
    let st_pre_1tick = std::time::UNIX_EPOCH - Duration::from_nanos(100);
    assert_eq!(
        UtcTimestamp::from_system_time(st_pre_1tick)
            .unwrap()
            .as_str(),
        "1969-12-31T23:59:59Z"
    );
    assert_eq!(
        system_time_delta_to_unix_secs(Err(Duration::from_nanos(1))).unwrap(),
        -1
    );
    let st_pre_exact = std::time::UNIX_EPOCH - Duration::from_secs(1);
    assert_eq!(
        UtcTimestamp::from_system_time(st_pre_exact)
            .unwrap()
            .as_str(),
        "1969-12-31T23:59:59Z"
    );
    assert_eq!(
        system_time_delta_to_unix_secs(Ok(Duration::from_secs(u64::MAX)))
            .unwrap_err()
            .code(),
        "invalid_timestamp"
    );
    assert_eq!(
        system_time_delta_to_unix_secs(Err(Duration::new(u64::MAX, 1)))
            .unwrap_err()
            .code(),
        "invalid_timestamp"
    );

    let live_now = UtcTimestamp::now().unwrap();
    assert_eq!(live_now.as_str().len(), UtcTimestamp::LEN);
    assert_eq!(UtcTimestamp::MIN_UNIX_SECS, MIN_UNIX_SECS);
    assert_eq!(UtcTimestamp::MAX_UNIX_SECS, MAX_UNIX_SECS);
    assert_eq!(UtcTimestamp::LEN, UTC_TIMESTAMP_LEN);
    assert_eq!(
        UtcTimestamp::UNIX_EPOCH
            .checked_add_secs(3661)
            .unwrap()
            .as_str(),
        "1970-01-01T01:01:01Z"
    );
    assert_eq!(
        UtcTimestamp::UNIX_EPOCH
            .checked_add_secs(-1)
            .unwrap()
            .as_str(),
        "1969-12-31T23:59:59Z"
    );

    // Golden refusal vectors.
    for bad in [
        "",
        "2026-12-29T00:00:00.123Z",
        "2026-12-29T00:00:00+00:00",
        "2026-12-29T00:00:00-00:00",
        "2026-12-29T00:00:00z",
        "2026-12-29t00:00:00Z",
        "2026-12-29T00:00:00Z\n",
        "\u{0662}\u{0660}\u{0662}\u{0666}-12-29T00:00:00Z",
        "2026/12-29T00:00:00Z",
        "2026-12/29T00:00:00Z",
        "2026-12-29T00-00:00Z",
        "2026-12-29T00:00-00Z",
        "1900-02-29T00:00:00Z",
        "2026-02-29T00:00:00Z",
        "2026-04-31T00:00:00Z",
        "2026-06-31T00:00:00Z",
        "2026-09-31T00:00:00Z",
        "2026-11-31T00:00:00Z",
        "2026-00-15T00:00:00Z",
        "2026-13-15T00:00:00Z",
        "2026-01-00T00:00:00Z",
        "2026-01-32T00:00:00Z",
        "2026-12-29T24:00:00Z",
        "2026-12-29T23:60:00Z",
        "2026-12-29T23:59:60Z",
        "/026-12-29T00:00:00Z",
        "2026-:2-29T00:00:00Z",
    ] {
        assert_eq!(
            UtcTimestamp::parse(bad).unwrap_err().code(),
            "invalid_timestamp"
        );
    }
    // Every digit slot rejected when replaced with non-digits (`/` < `'0'` and `:` > `'9'`).
    let template = *b"2026-12-29T13:45:59Z";
    for pos in [0, 1, 2, 3, 5, 6, 8, 9, 11, 12, 14, 15, 17, 18] {
        for bad_byte in *b"/:" {
            let mut mutated = template;
            mutated[pos] = bad_byte;
            assert!(UtcTimestamp::parse_bytes_const(&mutated).is_err());
        }
    }
    assert_eq!(
        UtcTimestamp::from_bytes(b"\xff\xff\xff\xff-12-29T00:00:00Z")
            .unwrap_err()
            .code(),
        "invalid_timestamp"
    );
    assert_eq!(
        UtcTimestamp::from_unix_secs(MIN_UNIX_SECS - 1)
            .unwrap_err()
            .code(),
        "invalid_timestamp"
    );
    assert_eq!(
        UtcTimestamp::from_unix_secs(MAX_UNIX_SECS + 1)
            .unwrap_err()
            .code(),
        "invalid_timestamp"
    );
    assert_eq!(
        UtcTimestamp::MAX.checked_add_secs(1).unwrap_err().code(),
        "invalid_timestamp"
    );
    assert_eq!(
        UtcTimestamp::MAX
            .checked_add_secs(i64::MAX)
            .unwrap_err()
            .code(),
        "invalid_timestamp"
    );
    assert_eq!(
        UtcTimestamp::MIN.checked_add_secs(-1).unwrap_err().code(),
        "invalid_timestamp"
    );
}
