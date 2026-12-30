//! Polite background worker scheduling and I/O priority (`QoS`).

use std::io;

use crate::error::{Result, map_io};

/// Lower priority for background maintenance, compaction, or watch worker threads.
///
/// Platform behavior:
/// - **macOS:** `pthread_set_qos_class_self_np(QOS_CLASS_UTILITY, 0)` on the calling
///   thread.
/// - **Linux:** `setpriority(PRIO_PROCESS, 0, 10)` (`nice = 10`) paired with best-effort
///   `ioprio_set` (`IOPRIO_CLASS_BE`, level `7`) on the calling thread (`TID`).
/// - **Windows:** `SetPriorityClass(GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS)`.
pub fn set_background_qos() -> Result<()> {
    finish_qos_result(sys_set_background_qos())
}

pub(crate) fn finish_qos_result(res: io::Result<()>) -> Result<()> {
    map_io(res, "set_background_qos", std::path::Path::new("<self>"))
}

#[cfg(any(target_os = "macos", test))]
pub(crate) fn check_errno_return(rc: i32) -> io::Result<()> {
    if rc == 0 {
        Ok(())
    } else {
        Err(io::Error::from_raw_os_error(rc))
    }
}

#[cfg(any(target_os = "linux", test))]
pub(crate) fn combine_linux_qos(
    nice_rc: i32,
    nice_err: io::Error,
    ioprio_rc: i64,
) -> io::Result<()> {
    if nice_rc == 0 || ioprio_rc == 0 {
        Ok(())
    } else {
        Err(nice_err)
    }
}

#[cfg(target_os = "macos")]
fn sys_set_background_qos() -> io::Result<()> {
    // SAFETY: `pthread_set_qos_class_self_np` operates strictly on the calling pthread
    // with a valid `QOS_CLASS_UTILITY` constant and `0` relative priority.
    #[expect(unsafe_code)]
    let rc =
        unsafe { libc::pthread_set_qos_class_self_np(libc::qos_class_t::QOS_CLASS_UTILITY, 0) };
    check_errno_return(rc)
}

#[cfg(target_os = "linux")]
fn sys_set_background_qos() -> io::Result<()> {
    const IOPRIO_WHO_PROCESS: libc::c_int = 1;
    const IOPRIO_CLASS_BE: libc::c_int = 2;
    const IOPRIO_PRIO_LOW: libc::c_int = (IOPRIO_CLASS_BE << 13) | 7;

    // SAFETY: `setpriority(PRIO_PROCESS, 0, 10)` targets the calling Linux thread (`who = 0`)
    // and passes no pointers.
    #[expect(unsafe_code)]
    let nice_rc = unsafe { libc::setpriority(libc::PRIO_PROCESS, 0, 10) };
    let nice_err = io::Error::last_os_error();

    // SAFETY: `syscall(SYS_ioprio_set, ...)` passes three integer arguments targeting the
    // calling thread (`who = 0`) with best-effort I/O priority class/level.
    #[expect(unsafe_code)]
    let ioprio_rc = unsafe {
        libc::syscall(
            libc::SYS_ioprio_set,
            IOPRIO_WHO_PROCESS,
            0 as libc::c_int,
            IOPRIO_PRIO_LOW,
        )
    };
    combine_linux_qos(nice_rc, nice_err, ioprio_rc)
}

#[cfg(windows)]
pub(crate) fn check_win_bool(ok: i32, last_err: io::Error) -> io::Result<()> {
    if ok != 0 { Ok(()) } else { Err(last_err) }
}

#[cfg(windows)]
fn sys_set_background_qos() -> io::Result<()> {
    use windows_sys::Win32::System::Threading::{
        BELOW_NORMAL_PRIORITY_CLASS, GetCurrentProcess, SetPriorityClass,
    };

    // SAFETY: `GetCurrentProcess()` returns the current process pseudo-handle (`-1`),
    // which is always valid and requires no `CloseHandle`, and `SetPriorityClass` takes
    // only that handle and a valid priority class flag.
    #[expect(unsafe_code)]
    let ok = unsafe { SetPriorityClass(GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS) };
    check_win_bool(ok, io::Error::last_os_error())
}
