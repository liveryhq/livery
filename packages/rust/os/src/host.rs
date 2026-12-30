//! Canonical Livery 8-host classification and `<PREFIX>_DATA_DIR` / platform directory
//! discovery matching `footman` and `toolroom`.

use std::env;
use std::fmt;
use std::path::{Path, PathBuf};
use std::str::FromStr;

use crate::error::{OsError, Result};

/// Operating system family in Livery's closed host model.
#[derive(Copy, Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Platform {
    /// Linux (`glibc` or `musl`).
    Linux,
    /// Apple macOS (`Darwin`).
    Macos,
    /// Microsoft Windows.
    Windows,
}

impl Platform {
    /// Return the canonical lowercase platform identifier.
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Linux => "linux",
            Self::Macos => "macos",
            Self::Windows => "windows",
        }
    }
}

impl fmt::Display for Platform {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// CPU architecture in Livery's closed host model.
#[derive(Copy, Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Arch {
    /// 64-bit ARM (`aarch64` / `arm64`).
    Arm64,
    /// 64-bit x86 (`x86_64` / `amd64` / `x64`).
    X64,
}

impl Arch {
    /// Return the canonical lowercase architecture identifier.
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Arm64 => "arm64",
            Self::X64 => "x64",
        }
    }
}

impl fmt::Display for Arch {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Linux C runtime ABI classification.
#[derive(Copy, Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum LinuxLibc {
    /// GNU C Library (`linux-x64`, `linux-arm64`).
    Glibc,
    /// musl libc (`linux-x64-musl`, `linux-arm64-musl`).
    Musl,
}

impl LinuxLibc {
    /// Return the canonical lowercase libc identifier.
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Glibc => "glibc",
            Self::Musl => "musl",
        }
    }
}

impl fmt::Display for LinuxLibc {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Closed set of eight canonical Livery host keys in ASCII-sorted order.
#[derive(Copy, Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Host {
    /// `linux-arm64` (`aarch64` Linux with `glibc`).
    LinuxArm64,
    /// `linux-arm64-musl` (`aarch64` Linux with `musl`).
    LinuxArm64Musl,
    /// `linux-x64` (`x86_64` Linux with `glibc`).
    LinuxX64,
    /// `linux-x64-musl` (`x86_64` Linux with `musl`).
    LinuxX64Musl,
    /// `macos-arm64` (Apple Silicon macOS).
    MacosArm64,
    /// `macos-x64` (Intel `x86_64` macOS).
    MacosX64,
    /// `windows-arm64` (`aarch64` Windows).
    WindowsArm64,
    /// `windows-x64` (`x86_64` Windows).
    WindowsX64,
}

/// All eight canonical Livery host keys in ASCII-sorted order.
pub const ALL_HOSTS: [Host; 8] = [
    Host::LinuxArm64,
    Host::LinuxArm64Musl,
    Host::LinuxX64,
    Host::LinuxX64Musl,
    Host::MacosArm64,
    Host::MacosX64,
    Host::WindowsArm64,
    Host::WindowsX64,
];

/// Six standard default Livery host keys locked when `[toolroom] hosts` is omitted.
pub const DEFAULT_HOSTS: [Host; 6] = [
    Host::LinuxArm64,
    Host::LinuxX64,
    Host::MacosArm64,
    Host::MacosX64,
    Host::WindowsArm64,
    Host::WindowsX64,
];

const GLIBC_LOADERS_X64: &[&str] = &[
    "/lib64/ld-linux-x86-64.so.2",
    "/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2",
];

const GLIBC_LOADERS_ARM64: &[&str] = &[
    "/lib/ld-linux-aarch64.so.1",
    "/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1",
];

impl Host {
    /// Return the canonical Livery host key string (for example `"macos-arm64"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::LinuxArm64 => "linux-arm64",
            Self::LinuxArm64Musl => "linux-arm64-musl",
            Self::LinuxX64 => "linux-x64",
            Self::LinuxX64Musl => "linux-x64-musl",
            Self::MacosArm64 => "macos-arm64",
            Self::MacosX64 => "macos-x64",
            Self::WindowsArm64 => "windows-arm64",
            Self::WindowsX64 => "windows-x64",
        }
    }

    /// Parse one of the eight canonical Livery host strings without allocating on failure.
    #[inline]
    pub(crate) fn parse_opt(raw: &str) -> Option<Self> {
        match raw {
            "linux-arm64" => Some(Self::LinuxArm64),
            "linux-arm64-musl" => Some(Self::LinuxArm64Musl),
            "linux-x64" => Some(Self::LinuxX64),
            "linux-x64-musl" => Some(Self::LinuxX64Musl),
            "macos-arm64" => Some(Self::MacosArm64),
            "macos-x64" => Some(Self::MacosX64),
            "windows-arm64" => Some(Self::WindowsArm64),
            "windows-x64" => Some(Self::WindowsX64),
            _ => None,
        }
    }

    /// Parse one of the eight canonical Livery host strings.
    pub fn parse(raw: &str) -> Result<Self> {
        match Self::parse_opt(raw) {
            Some(host) => Ok(host),
            None => Err(OsError::UnsupportedHost {
                detail: format!("unknown host key {raw:?}"),
            }),
        }
    }

    /// Return the [`Platform`] component of this host.
    #[inline]
    pub const fn platform(self) -> Platform {
        match self {
            Self::LinuxArm64 | Self::LinuxArm64Musl | Self::LinuxX64 | Self::LinuxX64Musl => {
                Platform::Linux
            }
            Self::MacosArm64 | Self::MacosX64 => Platform::Macos,
            Self::WindowsArm64 | Self::WindowsX64 => Platform::Windows,
        }
    }

    /// Return the [`Arch`] component of this host.
    #[inline]
    pub const fn arch(self) -> Arch {
        match self {
            Self::LinuxArm64 | Self::LinuxArm64Musl | Self::MacosArm64 | Self::WindowsArm64 => {
                Arch::Arm64
            }
            Self::LinuxX64 | Self::LinuxX64Musl | Self::MacosX64 | Self::WindowsX64 => Arch::X64,
        }
    }

    /// Return the [`LinuxLibc`] variant for Linux hosts, or `None` on macOS and Windows.
    #[inline]
    pub const fn linux_libc(self) -> Option<LinuxLibc> {
        match self {
            Self::LinuxArm64 | Self::LinuxX64 => Some(LinuxLibc::Glibc),
            Self::LinuxArm64Musl | Self::LinuxX64Musl => Some(LinuxLibc::Musl),
            Self::MacosArm64 | Self::MacosX64 | Self::WindowsArm64 | Self::WindowsX64 => None,
        }
    }

    /// Return `true` when this host targets Linux `musl`.
    #[inline]
    pub const fn is_musl(self) -> bool {
        matches!(self, Self::LinuxArm64Musl | Self::LinuxX64Musl)
    }

    /// Return the architectural `glibc` dynamic loader paths probed on Linux hosts.
    #[inline]
    pub(crate) const fn glibc_loaders(arch: Arch) -> &'static [&'static str] {
        match arch {
            Arch::X64 => GLIBC_LOADERS_X64,
            Arch::Arm64 => GLIBC_LOADERS_ARM64,
        }
    }

    /// Classify a `(platform, arch, linux_libc)` triple without allocating on failure.
    pub(crate) fn classify_parts(
        platform: &str,
        arch: &str,
        linux_libc: Option<LinuxLibc>,
    ) -> core::result::Result<Self, &'static str> {
        let parsed_platform = match platform {
            "linux" | "Linux" => Platform::Linux,
            "macos" | "Darwin" | "darwin" => Platform::Macos,
            "windows" | "Windows" => Platform::Windows,
            _ => return Err("platform"),
        };
        let parsed_arch = if arch.eq_ignore_ascii_case("x86_64")
            || arch.eq_ignore_ascii_case("amd64")
            || arch.eq_ignore_ascii_case("x64")
        {
            Arch::X64
        } else if arch.eq_ignore_ascii_case("aarch64") || arch.eq_ignore_ascii_case("arm64") {
            Arch::Arm64
        } else {
            return Err("arch");
        };

        if parsed_platform != Platform::Linux && linux_libc.is_some() {
            return Err("linux_libc");
        }

        let is_musl = matches!(linux_libc, Some(LinuxLibc::Musl));
        Ok(match (parsed_platform, parsed_arch) {
            (Platform::Linux, Arch::Arm64) => {
                if is_musl {
                    Self::LinuxArm64Musl
                } else {
                    Self::LinuxArm64
                }
            }
            (Platform::Linux, Arch::X64) => {
                if is_musl {
                    Self::LinuxX64Musl
                } else {
                    Self::LinuxX64
                }
            }
            (Platform::Macos, Arch::Arm64) => Self::MacosArm64,
            (Platform::Macos, Arch::X64) => Self::MacosX64,
            (Platform::Windows, Arch::Arm64) => Self::WindowsArm64,
            (Platform::Windows, Arch::X64) => Self::WindowsX64,
        })
    }

    /// Classify a `(platform, arch, linux_libc)` triple into a canonical [`Host`].
    ///
    /// Accepts `std::env::consts::OS` / `uname` spellings (`"linux"`, `"Linux"`,
    /// `"macos"`, `"Darwin"`, `"windows"`, `"Windows"`) and `std::env::consts::ARCH` /
    /// `uname -m` spellings (`"x86_64"`, `"amd64"`, `"x64"`, `"aarch64"`, `"arm64"`).
    /// On Linux, `linux_libc` defaults to `Glibc` when `None`.
    pub fn from_parts(platform: &str, arch: &str, linux_libc: Option<LinuxLibc>) -> Result<Self> {
        match Self::classify_parts(platform, arch, linux_libc) {
            Ok(host) => Ok(host),
            Err("platform") => Err(OsError::UnsupportedHost {
                detail: format!("unsupported platform {platform:?}"),
            }),
            Err("arch") => Err(OsError::UnsupportedHost {
                detail: format!("unsupported CPU architecture {arch:?}"),
            }),
            Err(_) => Err(OsError::UnsupportedHost {
                detail: format!("linux_libc cannot be set for non-Linux platform {platform:?}"),
            }),
        }
    }

    /// Detect the current runtime [`Host`].
    ///
    /// On Linux, probes standard `glibc` dynamic loader paths on disk so static-`musl`
    /// binaries running on a `glibc` distribution report `linux-x64` or `linux-arm64`.
    pub fn detect() -> Result<Self> {
        Self::detect_with_override(None)
    }

    /// Detect the current runtime [`Host`], honoring `<PREFIX>_HOST` when `env_prefix`
    /// is provided (for example `Some("TOOLROOM")` reads `TOOLROOM_HOST`).
    pub fn detect_with_override(env_prefix: Option<&str>) -> Result<Self> {
        detect_host_with(
            env_prefix,
            env::consts::OS,
            env::consts::ARCH,
            env_var_opt,
            loader_path_exists,
        )
    }
}

pub(crate) fn env_var_opt(key: &str) -> Option<String> {
    env::var(key).ok()
}

pub(crate) fn loader_path_exists(loader: &str) -> bool {
    Path::new(loader).exists()
}

pub(crate) fn detect_host_with(
    prefix: Option<&str>,
    os: &str,
    arch: &str,
    get_env: impl Fn(&str) -> Option<String>,
    loader_exists: impl Fn(&str) -> bool,
) -> Result<Host> {
    if let Some(raw_prefix) = prefix {
        let norm = normalize_env_prefix(raw_prefix);
        if !norm.is_empty()
            && let Some(override_val) = non_empty_env(&format!("{norm}_HOST"), &get_env)
        {
            return Host::parse(&override_val);
        }
    }
    let base = Host::from_parts(os, arch, None)?;
    if base.platform() == Platform::Linux {
        let has_glibc = Host::glibc_loaders(base.arch())
            .iter()
            .any(|p| loader_exists(p));
        let libc = if has_glibc {
            LinuxLibc::Glibc
        } else {
            LinuxLibc::Musl
        };
        return Host::from_parts(os, arch, Some(libc));
    }
    Ok(base)
}

impl fmt::Display for Host {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for Host {
    type Err = OsError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
    }
}

fn normalize_env_prefix(prefix: &str) -> String {
    prefix.trim().trim_end_matches('_').to_ascii_uppercase()
}

pub(crate) fn expand_tilde_with(raw: &str, home: Option<&Path>) -> PathBuf {
    if raw == "~"
        && let Some(h) = home
    {
        return h.to_path_buf();
    }
    if let Some(rest) = raw.strip_prefix("~/").or_else(|| raw.strip_prefix("~\\"))
        && let Some(h) = home
    {
        return h.join(rest);
    }
    PathBuf::from(raw)
}

fn resolve_home_with(
    platform: Platform,
    get_env: &impl Fn(&str) -> Option<String>,
) -> Option<PathBuf> {
    match platform {
        Platform::Windows => non_empty_env("USERPROFILE", get_env)
            .or_else(|| non_empty_env("HOME", get_env))
            .map(PathBuf::from),
        Platform::Linux | Platform::Macos => non_empty_env("HOME", get_env).map(PathBuf::from),
    }
}

fn non_empty_env(name: &str, get_env: &impl Fn(&str) -> Option<String>) -> Option<String> {
    get_env(name).and_then(|v| {
        let t = v.trim();
        if t.is_empty() {
            None
        } else {
            Some(t.to_owned())
        }
    })
}

/// User directory category resolved by [`user_dir`].
#[derive(Copy, Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum DirKind {
    /// Persistent application data (`<PREFIX>_DATA_DIR`).
    Data,
    /// Ephemeral application cache (`<PREFIX>_CACHE_DIR`).
    Cache,
    /// User configuration (`<PREFIX>_CONFIG_DIR`).
    Config,
}

impl DirKind {
    /// Return the canonical lowercase directory kind name (`"data"`, `"cache"`, or `"config"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Data => "data",
            Self::Cache => "cache",
            Self::Config => "config",
        }
    }

    const fn env_suffix(self) -> &'static str {
        match self {
            Self::Data => "DATA_DIR",
            Self::Cache => "CACHE_DIR",
            Self::Config => "CONFIG_DIR",
        }
    }

    const fn xdg_var(self) -> &'static str {
        match self {
            Self::Data => "XDG_DATA_HOME",
            Self::Cache => "XDG_CACHE_HOME",
            Self::Config => "XDG_CONFIG_HOME",
        }
    }

    const fn xdg_segments(self) -> &'static [&'static str] {
        match self {
            Self::Data => &[".local", "share"],
            Self::Cache => &[".cache"],
            Self::Config => &[".config"],
        }
    }
}

impl fmt::Display for DirKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// User directory layout convention passed to [`user_dir`].
#[derive(Copy, Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum DirLayout {
    /// Native OS conventions on macOS (`~/Library/...`) and Windows (`%LOCALAPPDATA%` /
    /// `%APPDATA%`), and XDG on Linux (`toolroom` convention).
    Platform,
    /// XDG environment variables and dotfile defaults across all platforms (`footman`
    /// convention).
    Xdg,
}

impl DirLayout {
    /// Return the canonical lowercase layout name (`"platform"` or `"xdg"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Platform => "platform",
            Self::Xdg => "xdg",
        }
    }
}

impl fmt::Display for DirLayout {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Resolve a user data, cache, or configuration directory for `app_name`.
///
/// Precedence:
/// 1. `<PREFIX>_DATA_DIR` / `<PREFIX>_CACHE_DIR` / `<PREFIX>_CONFIG_DIR` when
///    `env_prefix` is non-empty (with leading `~` expanded).
/// 2. When `layout` is [`DirLayout::Xdg`] (or on Linux under [`DirLayout::Platform`]):
///    `$XDG_DATA_HOME` (`~/.local/share`), `$XDG_CACHE_HOME` (`~/.cache`), or
///    `$XDG_CONFIG_HOME` (`~/.config`) joined with `app_name`.
/// 3. When `layout` is [`DirLayout::Platform`] on macOS:
///    `~/Library/Application Support/<app_name>` for [`DirKind::Data`] and
///    [`DirKind::Config`], and `~/Library/Caches/<app_name>` for [`DirKind::Cache`].
/// 4. When `layout` is [`DirLayout::Platform`] on Windows:
///    `%LOCALAPPDATA%\<app_name>` (`Data`), `%LOCALAPPDATA%\<app_name>\Cache` (`Cache`),
///    and `%APPDATA%\<app_name>` (`Config`), falling back to `%USERPROFILE%\AppData\...`.
pub fn user_dir(
    kind: DirKind,
    layout: DirLayout,
    env_prefix: &str,
    app_name: &str,
) -> Result<PathBuf> {
    user_dir_with(
        current_platform(),
        kind,
        layout,
        env_prefix,
        app_name,
        |k| env::var(k).ok(),
    )
}

pub(crate) fn user_dir_with(
    platform: Platform,
    kind: DirKind,
    layout: DirLayout,
    prefix: &str,
    app_name: &str,
    get_env: impl Fn(&str) -> Option<String>,
) -> Result<PathBuf> {
    let home = resolve_home_with(platform, &get_env);
    let norm = normalize_env_prefix(prefix);
    if !norm.is_empty() {
        let var = format!("{norm}_{}", kind.env_suffix());
        if let Some(override_val) = non_empty_env(&var, &get_env) {
            return Ok(expand_tilde_with(&override_val, home.as_deref()));
        }
    }

    if layout == DirLayout::Xdg || platform == Platform::Linux {
        if let Some(xdg) = non_empty_env(kind.xdg_var(), &get_env) {
            return Ok(expand_tilde_with(&xdg, home.as_deref()).join(app_name));
        }
        let missing_var = if platform == Platform::Windows {
            "USERPROFILE"
        } else {
            "HOME"
        };
        let mut base = home.ok_or(OsError::MissingHomeDir { var: missing_var })?;
        for seg in kind.xdg_segments() {
            base.push(seg);
        }
        base.push(app_name);
        return Ok(base);
    }

    if platform == Platform::Macos {
        let base = home.ok_or(OsError::MissingHomeDir { var: "HOME" })?;
        let sub = match kind {
            DirKind::Data | DirKind::Config => "Application Support",
            DirKind::Cache => "Caches",
        };
        return Ok(base.join("Library").join(sub).join(app_name));
    }

    // Windows + DirLayout::Platform
    match kind {
        DirKind::Data => {
            if let Some(local) = non_empty_env("LOCALAPPDATA", &get_env) {
                return Ok(PathBuf::from(local).join(app_name));
            }
            let base = home.ok_or(OsError::MissingHomeDir { var: "USERPROFILE" })?;
            Ok(base.join("AppData").join("Local").join(app_name))
        }
        DirKind::Cache => {
            if let Some(local) = non_empty_env("LOCALAPPDATA", &get_env) {
                return Ok(PathBuf::from(local).join(app_name).join("Cache"));
            }
            let base = home.ok_or(OsError::MissingHomeDir { var: "USERPROFILE" })?;
            Ok(base
                .join("AppData")
                .join("Local")
                .join(app_name)
                .join("Cache"))
        }
        DirKind::Config => {
            if let Some(roaming) = non_empty_env("APPDATA", &get_env) {
                return Ok(PathBuf::from(roaming).join(app_name));
            }
            let base = home.ok_or(OsError::MissingHomeDir { var: "USERPROFILE" })?;
            Ok(base.join("AppData").join("Roaming").join(app_name))
        }
    }
}

#[cfg(target_os = "macos")]
const fn current_platform() -> Platform {
    Platform::Macos
}

#[cfg(target_os = "linux")]
const fn current_platform() -> Platform {
    Platform::Linux
}

#[cfg(windows)]
const fn current_platform() -> Platform {
    Platform::Windows
}
