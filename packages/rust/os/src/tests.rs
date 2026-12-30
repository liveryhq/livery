use std::error::Error as _;
use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::Duration;

use crate::atomic::{
    create_unique_staging, effective_parent, finish_dir_commit_new, finish_fullfsync_rc,
    finish_unlink_result, is_already_exists_link_err, is_windows_transient_io_err,
    publish_hardlink_if_absent, replace_existing_via_backup, retry_transient_io, sleep_micros,
    sync_parent_dir, validate_target_name,
};
use crate::error::map_io_pair;
use crate::host::{
    detect_host_with, env_var_opt, expand_tilde_with, loader_path_exists,
    resolve_platform_data_dir_with, resolve_xdg_dir_with,
};
use crate::io::{read_exact_at_with, retry_interrupted};
use crate::qos::{check_errno_return, combine_linux_qos, finish_qos_result};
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
        let _ = fs::remove_dir_all(&self.0);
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
            OsError::NoAllowedRung {
                src: PathBuf::from("a"),
                dst: PathBuf::from("b"),
            },
            "no_allowed_rung",
            "no allowed materialisation rung",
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
    finish_fullfsync_rc(0, &open_handle).unwrap();
    finish_fullfsync_rc(-1, &open_handle).unwrap();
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

    #[cfg(windows)]
    {
        use std::ffi::OsString;
        use std::os::windows::ffi::OsStringExt;
        let bad = PathBuf::from(OsString::from_wide(&[b'a' as u16, 0, b'b' as u16]));
        assert!(atomic::encode_wide_nul(&bad).is_err());
    }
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
    fs::write(ad1.staging_path().join("v.txt"), b"1.0").unwrap();
    ad1.commit_new().unwrap();
    assert_eq!(fs::read(view.join("v.txt")).unwrap(), b"1.0");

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

    let live = current_host().unwrap();
    assert_eq!(Host::detect().unwrap(), live);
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

    assert_eq!(
        expand_tilde_with("~", Some(Path::new("/Users/alice"))),
        PathBuf::from("/Users/alice")
    );
    assert_eq!(
        expand_tilde_with("~/custom", Some(Path::new("/Users/alice"))),
        PathBuf::from("/Users/alice/custom")
    );
    assert_eq!(expand_tilde_with("~", None), PathBuf::from("~"));

    let over = resolve_platform_data_dir_with(Platform::Macos, "toolroom", "toolroom", |k| {
        [("HOME", "/Users/alice"), ("TOOLROOM_DATA_DIR", "~/tr-data")]
            .into_iter()
            .find(|(name, _)| *name == k)
            .map(|(_, val)| val.to_owned())
    })
    .unwrap();
    assert_eq!(over, PathBuf::from("/Users/alice/tr-data"));

    let mac_def = resolve_platform_data_dir_with(Platform::Macos, "toolroom", "toolroom", |k| {
        (k == "HOME").then(|| "/Users/alice".to_owned())
    })
    .unwrap();
    assert_eq!(
        mac_def,
        PathBuf::from("/Users/alice")
            .join("Library")
            .join("Application Support")
            .join("toolroom")
    );

    let win_local =
        resolve_platform_data_dir_with(Platform::Windows, "toolroom", "toolroom", |k| {
            (k == "LOCALAPPDATA").then(|| "C:\\Users\\alice\\AppData\\Local".to_owned())
        })
        .unwrap();
    assert_eq!(
        win_local,
        PathBuf::from("C:\\Users\\alice\\AppData\\Local").join("toolroom")
    );

    let win_profile = resolve_platform_data_dir_with(Platform::Windows, "", "toolroom", |k| {
        (k == "USERPROFILE").then(|| "C:\\Users\\alice".to_owned())
    })
    .unwrap();
    assert_eq!(
        win_profile,
        PathBuf::from("C:\\Users\\alice")
            .join("AppData")
            .join("Local")
            .join("toolroom")
    );

    let lin_xdg = resolve_platform_data_dir_with(Platform::Linux, "toolroom", "toolroom", |k| {
        if k == "HOME" {
            Some("/home/alice".to_owned())
        } else if k == "XDG_DATA_HOME" {
            Some("~/xdg".to_owned())
        } else {
            None
        }
    })
    .unwrap();
    assert_eq!(lin_xdg, PathBuf::from("/home/alice/xdg").join("toolroom"));

    let lin_def = resolve_platform_data_dir_with(Platform::Linux, "toolroom", "toolroom", |k| {
        (k == "HOME").then(|| "/home/alice".to_owned())
    })
    .unwrap();
    assert_eq!(
        lin_def,
        PathBuf::from("/home/alice")
            .join(".local")
            .join("share")
            .join("toolroom")
    );

    assert_eq!(
        resolve_platform_data_dir_with(Platform::Linux, "toolroom", "toolroom", |_| None)
            .unwrap_err()
            .code(),
        "missing_home_dir"
    );
    assert_eq!(
        resolve_platform_data_dir_with(Platform::Macos, "toolroom", "toolroom", |_| None)
            .unwrap_err()
            .code(),
        "missing_home_dir"
    );
    assert_eq!(
        resolve_platform_data_dir_with(Platform::Windows, "toolroom", "toolroom", |_| None)
            .unwrap_err()
            .code(),
        "missing_home_dir"
    );

    let xdg_override = resolve_xdg_dir_with(
        Platform::Macos,
        "footman",
        "DATA_DIR",
        "XDG_DATA_HOME",
        &[".local", "share"],
        "footman",
        |k| (k == "FOOTMAN_DATA_DIR").then(|| "/opt/fm-data".to_owned()),
    )
    .unwrap();
    assert_eq!(xdg_override, PathBuf::from("/opt/fm-data"));

    let xdg_env = resolve_xdg_dir_with(
        Platform::Windows,
        "footman",
        "CACHE_DIR",
        "XDG_CACHE_HOME",
        &[".cache"],
        "footman",
        |k| (k == "XDG_CACHE_HOME").then(|| "/tmp/xdg-cache".to_owned()),
    )
    .unwrap();
    assert_eq!(xdg_env, PathBuf::from("/tmp/xdg-cache").join("footman"));

    let xdg_default = resolve_xdg_dir_with(
        Platform::Macos,
        "",
        "CONFIG_DIR",
        "XDG_CONFIG_HOME",
        &[".config"],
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
        resolve_xdg_dir_with(
            Platform::Windows,
            "footman",
            "DATA_DIR",
            "XDG_DATA_HOME",
            &[".local", "share"],
            "footman",
            |_| Some("   ".to_owned()),
        )
        .unwrap_err()
        .code(),
        "missing_home_dir"
    );
    assert_eq!(
        resolve_xdg_dir_with(
            Platform::Linux,
            "footman",
            "DATA_DIR",
            "XDG_DATA_HOME",
            &[".local", "share"],
            "footman",
            |_| None,
        )
        .unwrap_err()
        .code(),
        "missing_home_dir"
    );

    let _ = resolve_platform_data_dir("LIVERY_OS_UNSET_TEST_PREFIX", "livery");
    let _ = resolve_xdg_data_dir("LIVERY_OS_UNSET_TEST_PREFIX", "livery");
    let _ = resolve_xdg_cache_dir("LIVERY_OS_UNSET_TEST_PREFIX", "livery");
    let _ = resolve_xdg_config_dir("LIVERY_OS_UNSET_TEST_PREFIX", "livery");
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
