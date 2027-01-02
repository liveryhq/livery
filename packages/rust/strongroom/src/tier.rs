//! Unified `object_store`-shaped tier backend contract, Sans-IO in-memory and local
//! filesystem backends, source descriptors, range coalescing, and URL origin resolution.

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
#[cfg(feature = "fs")]
use std::fs;
#[cfg(feature = "fs")]
use std::io::{self, Write};
#[cfg(feature = "fs")]
use std::path::{Path, PathBuf};
#[cfg(feature = "fs")]
use std::str::FromStr;
#[cfg(feature = "fs")]
use std::sync::Arc;
use std::sync::Mutex;
use std::time::Duration;

#[cfg(feature = "fs")]
use livery_os::{
    AtomicFile, Durability, OsError, open_readonly_shared, read_bytes_retry, read_exact_at,
    replace_atomic, unlink_retry,
};

use crate::digest::Digest;
use crate::error::{FormatErrorKind, Result, StoreError};
#[cfg(feature = "fs")]
use crate::policy::DurabilityMode;

/// Default byte gap (`4096`) across which adjacent range requests coalesce.
#[cfg(feature = "http")]
pub(crate) const DEFAULT_COALESCE_GAP: u64 = 4096;
/// Default connect timeout (`3` seconds) for [`HttpSource`] and [`OriginHint`].
pub(crate) const DEFAULT_CONNECT_TIMEOUT: Duration = Duration::from_secs(3);
/// Default transfer timeout (`60` seconds) for [`HttpSource`] and [`OriginHint`]: the longest
/// wait for a response, and then for the next bytes of its body.
pub(crate) const DEFAULT_TRANSFER_TIMEOUT: Duration = Duration::from_secs(60);

/// Default for [`SourceLimits::object_bytes`] and `HttpTierOptions::max_body_bytes` (`4 GiB`,
/// or `512 MiB` on 32-bit targets).
pub(crate) const DEFAULT_MAX_SOURCE_OBJECT_BYTES: u64 = if cfg!(target_pointer_width = "32") {
    512 << 20
} else {
    4 << 30
};
/// Default for [`SourceLimits::index_bytes`] (`1 GiB`, or `256 MiB` on 32-bit targets).
pub(crate) const DEFAULT_MAX_SOURCE_INDEX_BYTES: u64 = if cfg!(target_pointer_width = "32") {
    256 << 20
} else {
    1 << 30
};
/// Default for [`SourceLimits::origin_bytes`] (`64 GiB`).
pub(crate) const DEFAULT_MAX_ORIGIN_BYTES: u64 = 64 << 30;

/// Most bytes that a store accepts from its sources in one reply.
///
/// A source decides how much it sends, so each limit holds while the reply arrives. What a
/// range or a pack entry may take follows from the index of the pack and from
/// [`StoreOptions::max_pack_entry_bytes`], and a `strongroom.cbor` may have 64 KiB.
///
/// [`StoreOptions::max_pack_entry_bytes`]: crate::StoreOptions::max_pack_entry_bytes
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub struct SourceLimits {
    /// Largest loose object read from a [`Source`] or an extra tier. Such an object is read
    /// into memory as a whole. `4 GiB` by default, or `512 MiB` on 32-bit targets.
    pub object_bytes: u64,
    /// Largest `listing.cbor` and largest pack index (`.idx`). A pack index has 56 bytes for
    /// each object, and a listing about 150 bytes for each pack and 34 for each loose object.
    /// `1 GiB` by default, or `256 MiB` on 32-bit targets.
    pub index_bytes: u64,
    /// Largest object written to disk from an [`OriginHint`] URL (`64 GiB` by default).
    pub origin_bytes: u64,
}

impl Default for SourceLimits {
    fn default() -> Self {
        Self {
            object_bytes: DEFAULT_MAX_SOURCE_OBJECT_BYTES,
            index_bytes: DEFAULT_MAX_SOURCE_INDEX_BYTES,
            origin_bytes: DEFAULT_MAX_ORIGIN_BYTES,
        }
    }
}

/// The error for a reply that passes its limit.
pub(crate) fn too_long_error(what: &str, max_len: u64) -> StoreError {
    StoreError::format(
        FormatErrorKind::OutOfRange,
        format!("{what} is longer than the limit of {max_len} bytes"),
    )
}

/// Operations and filesystem semantics supported by a [`Tier`].
///
/// Other crates start from [`TierCapabilities::default`], which supports every operation on a
/// local medium, and set the fields that differ.
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub struct TierCapabilities {
    /// Supports random-offset `get_range` / `get_ranges` reads.
    pub random_read: bool,
    /// Supports atomic non-overwriting `put(..., if_none_match = true)`.
    pub conditional_put: bool,
    /// Supports atomic byte-exact compare-and-swap via [`Tier::cas`].
    pub cas: bool,
    /// Supports prefix enumeration via `list(prefix)`.
    pub list_prefix: bool,
    /// Objects reside on a directly addressable local filesystem path.
    pub local_path: bool,
    /// Underlying storage is remote or network-mounted. Opening a store asks such a source
    /// for nothing.
    pub network_fs: bool,
}

impl Default for TierCapabilities {
    fn default() -> Self {
        Self {
            random_read: true,
            conditional_put: true,
            cas: true,
            list_prefix: true,
            local_path: false,
            network_fs: false,
        }
    }
}

/// Opaque authorization headers threaded through tier operations and stripped on
/// cross-origin redirects.
///
/// `Debug` shows the header names and hides the values.
#[derive(Clone, Default, PartialEq, Eq, Hash)]
pub struct Grant {
    headers: Vec<(String, String)>,
}

impl fmt::Debug for Grant {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        struct Redacted;
        impl fmt::Debug for Redacted {
            fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("<redacted>")
            }
        }
        f.write_str("Grant ")?;
        f.debug_map()
            .entries(self.headers.iter().map(|(name, _)| (name, Redacted)))
            .finish()
    }
}

impl Grant {
    /// Construct a [`Grant`] from `(header_name, header_value)` pairs.
    pub fn new(headers: Vec<(String, String)>) -> Self {
        Self { headers }
    }

    /// Borrow the ordered `(header_name, header_value)` pairs.
    #[inline]
    pub fn headers(&self) -> &[(String, String)] {
        &self.headers
    }

    /// Return the number of headers in this grant.
    #[inline]
    pub fn len(&self) -> usize {
        self.headers.len()
    }

    /// Return `true` when this grant carries no headers.
    #[inline]
    pub fn is_empty(&self) -> bool {
        self.headers.is_empty()
    }
}

/// Object key and byte length returned by [`Tier::head`] and [`Tier::list`].
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct ObjectMeta {
    key: String,
    size: u64,
}

impl ObjectMeta {
    /// Construct an [`ObjectMeta`] record.
    pub fn new(key: impl Into<String>, size: u64) -> Self {
        Self {
            key: key.into(),
            size,
        }
    }

    /// Borrow the slash-separated tier object key.
    #[inline]
    pub fn key(&self) -> &str {
        &self.key
    }

    /// Return the object size in bytes.
    #[inline]
    pub const fn size(&self) -> u64 {
        self.size
    }
}

/// Fill behavior when a read hits a [`FolderSource`] (`#[cfg(feature = "fs")]`).
#[cfg(feature = "fs")]
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum FillPolicy {
    /// Land a verified copy of the object into the local store (`"copy"`).
    #[default]
    Copy,
    /// Answer with a path into the source folder without duplicating bytes (`"reference"`).
    Reference,
}

#[cfg(feature = "fs")]
impl FillPolicy {
    /// Return the canonical wire spelling (`"copy"` or `"reference"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Copy => "copy",
            Self::Reference => "reference",
        }
    }

    /// Parse `"copy"` or `"reference"`.
    pub fn parse(s: &str) -> Result<Self> {
        match s {
            "copy" => Ok(Self::Copy),
            "reference" => Ok(Self::Reference),
            _ => Err(StoreError::format(
                FormatErrorKind::UnknownKind,
                format!("fill policy {s:?} is not copy or reference"),
            )),
        }
    }
}

#[cfg(feature = "fs")]
impl fmt::Display for FillPolicy {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

#[cfg(feature = "fs")]
impl FromStr for FillPolicy {
    type Err = StoreError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
    }
}

/// Local or shared folder in Strongroom layout consulted as a read-through source
/// (`#[cfg(feature = "fs")]`).
#[cfg(feature = "fs")]
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct FolderSource {
    path: PathBuf,
    fill: FillPolicy,
}

#[cfg(feature = "fs")]
impl FolderSource {
    /// Construct a [`FolderSource`] rooted at `path` with the given [`FillPolicy`].
    pub fn new(path: impl Into<PathBuf>, fill: FillPolicy) -> Self {
        Self {
            path: path.into(),
            fill,
        }
    }

    /// Borrow the source folder root path.
    #[inline]
    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Return the configured [`FillPolicy`].
    #[inline]
    pub const fn fill(&self) -> FillPolicy {
        self.fill
    }

    /// Format a human-readable source description for progress diagnostics.
    pub fn describe(&self) -> String {
        format!("folder {} ({})", self.path.display(), self.fill)
    }
}

/// HTTP base URL that serves the files of a store over static HTTP/HTTPS.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct HttpSource {
    base_url: String,
    connect_timeout: Duration,
    transfer_timeout: Duration,
}

impl HttpSource {
    /// Construct and validate an [`HttpSource`] with default timeouts (`3s` connect, `60s`
    /// transfer).
    pub fn new(base_url: impl Into<String>) -> Result<Self> {
        Self::with_timeouts(base_url, DEFAULT_CONNECT_TIMEOUT, DEFAULT_TRANSFER_TIMEOUT)
    }

    /// Construct and validate an [`HttpSource`] with explicit connect and transfer timeouts.
    ///
    /// `transfer_timeout` is the longest wait for a response, and then for the next bytes of
    /// its body. It does not limit how long a whole body takes.
    pub fn with_timeouts(
        base_url: impl Into<String>,
        connect_timeout: Duration,
        transfer_timeout: Duration,
    ) -> Result<Self> {
        let raw = base_url.into();
        let _ = ParsedHttpUrl::parse(&raw)?;
        Ok(Self {
            base_url: raw,
            connect_timeout,
            transfer_timeout,
        })
    }

    /// Borrow the base URL string.
    #[inline]
    pub fn base_url(&self) -> &str {
        &self.base_url
    }

    /// Return the connection establishment timeout.
    #[inline]
    pub const fn connect_timeout(&self) -> Duration {
        self.connect_timeout
    }

    /// Return the longest wait for a response, and then for the next bytes of its body.
    #[inline]
    pub const fn transfer_timeout(&self) -> Duration {
        self.transfer_timeout
    }

    /// Resolve a relative layout path against `base_url`.
    pub fn url(&self, relative: &str) -> String {
        format!("{}/{}", self.base_url.trim_end_matches('/'), relative)
    }

    /// Format a human-readable source description for progress diagnostics.
    pub fn describe(&self) -> String {
        format!("http {}", self.base_url)
    }
}

/// Single-object ingress URL paired with its expected [`Digest`].
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct OriginHint {
    digest: Digest,
    url: String,
    connect_timeout: Duration,
    transfer_timeout: Duration,
}

impl OriginHint {
    /// Construct and validate an [`OriginHint`] with default timeouts (`3s` connect, `60s`
    /// transfer).
    pub fn new(digest: Digest, url: impl Into<String>) -> Result<Self> {
        Self::with_timeouts(
            digest,
            url,
            DEFAULT_CONNECT_TIMEOUT,
            DEFAULT_TRANSFER_TIMEOUT,
        )
    }

    /// Construct and validate an [`OriginHint`] with explicit connect and transfer timeouts.
    ///
    /// `transfer_timeout` is the longest wait for a response, and then for the next bytes of
    /// its body. It does not limit how long a whole body takes.
    pub fn with_timeouts(
        digest: Digest,
        url: impl Into<String>,
        connect_timeout: Duration,
        transfer_timeout: Duration,
    ) -> Result<Self> {
        let raw = url.into();
        let _ = ParsedHttpUrl::parse(&raw)?;
        Ok(Self {
            digest,
            url: raw,
            connect_timeout,
            transfer_timeout,
        })
    }

    /// Return the expected object [`Digest`].
    #[inline]
    pub const fn digest(&self) -> Digest {
        self.digest
    }

    /// Borrow the ingress URL.
    #[inline]
    pub fn url(&self) -> &str {
        &self.url
    }

    /// Return the connection establishment timeout.
    #[inline]
    pub const fn connect_timeout(&self) -> Duration {
        self.connect_timeout
    }

    /// Return the longest wait for a response, and then for the next bytes of its body.
    #[inline]
    pub const fn transfer_timeout(&self) -> Duration {
        self.transfer_timeout
    }

    /// Format a human-readable source description for progress diagnostics.
    pub fn describe(&self) -> String {
        format!("origin {}", self.url)
    }
}

/// Configured read-through or explicit fetch source attached to a `Store`.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum Source {
    /// Local or shared folder in Strongroom layout (`#[cfg(feature = "fs")]`).
    #[cfg(feature = "fs")]
    Folder(FolderSource),
    /// Static HTTP/HTTPS mirror serving Strongroom layout.
    Http(HttpSource),
    /// Single-object ingress URL bound to one digest.
    Origin(OriginHint),
}

impl Source {
    /// Format a human-readable source description for progress diagnostics.
    pub fn describe(&self) -> String {
        match self {
            #[cfg(feature = "fs")]
            Self::Folder(s) => s.describe(),
            Self::Http(s) => s.describe(),
            Self::Origin(s) => s.describe(),
        }
    }
}

/// Validate a canonical relative slash-separated tier object key.
pub fn validate_tier_key(key: &str) -> Result<&str> {
    if key.bytes().any(|b| b == 0) {
        return Err(StoreError::format(
            FormatErrorKind::ForbiddenChar,
            format!("tier key {key:?} contains NUL"),
        ));
    }
    if key.is_empty() || key.starts_with('/') || key.ends_with('/') || key.contains('\\') {
        return Err(StoreError::format(
            FormatErrorKind::InvalidPath,
            format!("invalid tier key {key:?}"),
        ));
    }
    for part in key.split('/') {
        if part.is_empty() || part == "." || part == ".." {
            return Err(StoreError::format(
                FormatErrorKind::InvalidPath,
                format!("tier key {key:?} contains invalid segment {part:?}"),
            ));
        }
    }
    Ok(key)
}

/// Merge `(offset, length)` byte ranges separated by at most `max_gap` bytes.
///
/// Zero-length spans are omitted and overlapping or adjacent spans are coalesced in
/// ascending offset order.
pub fn coalesce_ranges(ranges: &[(u64, u64)], max_gap: u64) -> Vec<(u64, u64)> {
    let mut ordered: Vec<(u64, u64)> = ranges
        .iter()
        .copied()
        .filter(|&(_, len)| len > 0)
        .map(|(off, len)| (off, off.saturating_add(len)))
        .collect();
    if ordered.is_empty() {
        return Vec::new();
    }
    ordered.sort_unstable();
    let mut merged = Vec::with_capacity(ordered.len());
    let (mut cur_start, mut cur_end) = ordered[0];
    for &(start, end) in &ordered[1..] {
        if start <= cur_end.saturating_add(max_gap) {
            cur_end = cur_end.max(end);
        } else {
            merged.push((cur_start, cur_end - cur_start));
            cur_start = start;
            cur_end = end;
        }
    }
    merged.push((cur_start, cur_end - cur_start));
    merged
}

/// Normalized `(scheme, host, port)` tuple used for redirect credential isolation.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub(crate) struct HttpOrigin {
    pub(crate) scheme: String,
    pub(crate) host: String,
    pub(crate) port: u16,
}

/// Return `true` when `s` begins with an RFC 3986 URI scheme (`scheme://...`) rather than
/// containing `://` inside a relative path or query parameter (such as `/a?next=https://b`).
#[cfg(any(feature = "http", all(test, feature = "fs")))]
pub(crate) fn has_url_scheme(s: &str) -> bool {
    let Some((scheme, _)) = s.split_once("://") else {
        return false;
    };
    let mut bytes = scheme.bytes();
    let Some(first) = bytes.next() else {
        return false;
    };
    first.is_ascii_alphabetic()
        && bytes.all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.'))
}

/// Parsed HTTP or HTTPS URL supporting RFC 3986 relative `Location` resolution without
/// external URL crates.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct ParsedHttpUrl {
    pub(crate) origin: HttpOrigin,
    pub(crate) explicit_port: Option<u16>,
    pub(crate) path: String,
    pub(crate) query: Option<String>,
}

impl ParsedHttpUrl {
    pub(crate) fn parse(raw: &str) -> Result<Self> {
        let without_frag = raw.split('#').next().unwrap_or(raw);
        let Some((scheme_raw, rest)) = without_frag.split_once("://") else {
            return Err(StoreError::format(
                FormatErrorKind::InvalidPath,
                format!("URL {raw:?} is not http or https with a host"),
            ));
        };
        let scheme = scheme_raw.to_ascii_lowercase();
        let default_port = match scheme.as_str() {
            "http" => 80u16,
            "https" => 443u16,
            _ => {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidPath,
                    format!("URL {raw:?} has unsupported scheme {scheme_raw:?}"),
                ));
            }
        };
        if rest.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidPath,
                format!("URL {raw:?} is missing a host"),
            ));
        }
        let authority_end = rest.find(['/', '?']).unwrap_or(rest.len());
        let authority = &rest[..authority_end];
        let tail = &rest[authority_end..];
        if authority.is_empty() || authority.contains('@') {
            return Err(StoreError::format(
                FormatErrorKind::InvalidPath,
                format!("URL {raw:?} has invalid authority {authority:?}"),
            ));
        }

        let (host, explicit_port) = if let Some(after_open) = authority.strip_prefix('[') {
            let Some((ipv6, port_part)) = after_open.split_once(']') else {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidPath,
                    format!("URL {raw:?} has unclosed IPv6 literal"),
                ));
            };
            if ipv6.is_empty() {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidPath,
                    format!("URL {raw:?} has empty IPv6 host"),
                ));
            }
            let p = parse_optional_port(port_part, raw)?;
            (format!("[{}]", ipv6.to_ascii_lowercase()), p)
        } else if let Some((h, p_str)) = authority.rsplit_once(':') {
            if h.is_empty() {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidPath,
                    format!("URL {raw:?} is missing a host"),
                ));
            }
            let port = p_str
                .parse::<u16>()
                .ok()
                .filter(|&p| p > 0)
                .ok_or_else(|| {
                    StoreError::format(
                        FormatErrorKind::InvalidPath,
                        format!("URL {raw:?} has invalid port {p_str:?}"),
                    )
                })?;
            (h.to_ascii_lowercase(), Some(port))
        } else {
            (authority.to_ascii_lowercase(), None)
        };

        let (raw_path, query) = if let Some((p, q)) = tail.split_once('?') {
            (p, Some(q.to_owned()))
        } else {
            (tail, None)
        };
        let path = if raw_path.is_empty() {
            "/".to_owned()
        } else {
            normalize_url_path(raw_path)
        };

        Ok(Self {
            origin: HttpOrigin {
                scheme,
                host,
                port: explicit_port.unwrap_or(default_port),
            },
            explicit_port,
            path,
            query,
        })
    }

    #[cfg(any(feature = "http", all(test, feature = "fs")))]
    pub(crate) fn format_url(&self) -> String {
        let mut out = format!("{}://{}", self.origin.scheme, self.origin.host);
        if let Some(port) = self.explicit_port {
            out.push(':');
            out.push_str(&port.to_string());
        }
        out.push_str(&self.path);
        if let Some(ref q) = self.query {
            out.push('?');
            out.push_str(q);
        }
        out
    }

    #[cfg(any(feature = "http", all(test, feature = "fs")))]
    pub(crate) fn resolve_redirect(&self, location: &str) -> Result<Self> {
        let loc = location.split('#').next().unwrap_or(location);
        if loc.is_empty() {
            return Ok(self.clone());
        }
        if has_url_scheme(loc) {
            return Self::parse(loc);
        }
        if let Some(schemeless) = loc.strip_prefix("//") {
            return Self::parse(&format!(
                "{}:{}",
                self.origin.scheme,
                loc_with_slashes(schemeless)
            ));
        }
        let (rel_path, query) = if let Some((p, q)) = loc.split_once('?') {
            (p, Some(q.to_owned()))
        } else {
            (loc, None)
        };
        let merged_path = if rel_path.is_empty() {
            self.path.clone()
        } else if rel_path.starts_with('/') {
            normalize_url_path(rel_path)
        } else {
            let base_dir = self.path.rfind('/').map_or("/", |idx| &self.path[..=idx]);
            normalize_url_path(&format!("{base_dir}{rel_path}"))
        };
        Ok(Self {
            origin: self.origin.clone(),
            explicit_port: self.explicit_port,
            path: merged_path,
            query,
        })
    }
}

#[cfg(any(feature = "http", all(test, feature = "fs")))]
fn loc_with_slashes(schemeless: &str) -> String {
    format!("//{schemeless}")
}

fn parse_optional_port(port_part: &str, raw_url: &str) -> Result<Option<u16>> {
    if port_part.is_empty() {
        return Ok(None);
    }
    let Some(digits) = port_part.strip_prefix(':') else {
        return Err(StoreError::format(
            FormatErrorKind::InvalidPath,
            format!("URL {raw_url:?} has trailing characters after IPv6 host"),
        ));
    };
    let port = digits
        .parse::<u16>()
        .ok()
        .filter(|&p| p > 0)
        .ok_or_else(|| {
            StoreError::format(
                FormatErrorKind::InvalidPath,
                format!("URL {raw_url:?} has invalid port {digits:?}"),
            )
        })?;
    Ok(Some(port))
}

fn normalize_url_path(path: &str) -> String {
    let trailing_slash = path.ends_with('/') || path.ends_with("/.") || path.ends_with("/..");
    let mut stack: Vec<&str> = Vec::new();
    for seg in path.split('/') {
        match seg {
            "" | "." => {}
            ".." => {
                stack.pop();
            }
            other => stack.push(other),
        }
    }
    if stack.is_empty() {
        "/".to_owned()
    } else {
        let mut out = String::with_capacity(path.len() + 1);
        for seg in stack {
            out.push('/');
            out.push_str(seg);
        }
        if trailing_slash {
            out.push('/');
        }
        out
    }
}

/// Filter outbound request headers across an HTTP redirect hop.
///
/// Whenever `next_origin != initial_origin`, strips standard credential headers
/// (`Authorization`, `Cookie`, `Proxy-Authorization`) and every header name supplied by
/// an active [`Grant`].
#[cfg(any(feature = "http", all(test, feature = "fs")))]
pub(crate) fn filter_redirect_headers(
    headers: &[(String, String)],
    grant_names_lower: &[String],
    initial_origin: &HttpOrigin,
    next_origin: &HttpOrigin,
) -> Vec<(String, String)> {
    if next_origin == initial_origin {
        return headers.to_vec();
    }
    headers
        .iter()
        .filter(|(name, _)| {
            let lower = name.to_ascii_lowercase();
            !matches!(
                lower.as_str(),
                "authorization" | "cookie" | "proxy-authorization"
            ) && !grant_names_lower.iter().any(|g| g == &lower)
        })
        .cloned()
        .collect()
}

/// Synchronous storage tier interface mirroring `object_store`.
pub trait Tier: Send + Sync {
    /// Return the static [`TierCapabilities`] of this backend.
    fn capabilities(&self) -> TierCapabilities;

    /// Fetch the complete byte payload of `key`.
    fn get(&self, key: &str, grant: Option<&Grant>) -> Result<Vec<u8>>;

    /// Fetch the complete byte payload of `key`, and fail with the code `out_of_range` if it
    /// is longer than `max_len`.
    ///
    /// The default checks the length after [`Tier::get`] has read everything. A tier that
    /// reads from a place it does not trust overrides this and stops at the limit.
    fn get_at_most(&self, key: &str, max_len: u64, grant: Option<&Grant>) -> Result<Vec<u8>> {
        let data = self.get(key, grant)?;
        if data.len() as u64 > max_len {
            return Err(too_long_error(&format!("object {key:?}"), max_len));
        }
        Ok(data)
    }

    /// Fetch `length` bytes starting at `offset` inside `key`.
    fn get_range(
        &self,
        key: &str,
        offset: u64,
        length: u64,
        grant: Option<&Grant>,
    ) -> Result<Vec<u8>>;

    /// Fetch a batch of `(offset, length)` spans from `key`.
    fn get_ranges(
        &self,
        key: &str,
        ranges: &[(u64, u64)],
        grant: Option<&Grant>,
    ) -> Result<Vec<Vec<u8>>> {
        let mut out = Vec::with_capacity(ranges.len());
        for &(offset, length) in ranges {
            out.push(self.get_range(key, offset, length, grant)?);
        }
        Ok(out)
    }

    /// Inspect `key` existence and byte size without reading payload bytes.
    fn head(&self, key: &str, grant: Option<&Grant>) -> Result<ObjectMeta>;

    /// List objects under `prefix` in strictly ascending key order.
    fn list(&self, prefix: &str, grant: Option<&Grant>) -> Result<Vec<ObjectMeta>>;

    /// Atomically write `data` at `key`.
    ///
    /// When `if_none_match` is `true`, returns `Ok(false)` if an object of the same size
    /// already exists at `key`, or `Ok(true)` if written.
    fn put(
        &self,
        key: &str,
        data: &[u8],
        if_none_match: bool,
        grant: Option<&Grant>,
    ) -> Result<bool>;

    /// Atomically compare-and-swap `key` from `expected` (`None` requiring absence,
    /// `Some(bytes)` requiring exact byte equality) to `new_data`.
    ///
    /// Returns `Ok(true)` when updated, `Ok(false)` when current contents differed, or
    /// [`StoreError::PolicyDenied`] on read-only tiers (`capabilities().cas == false`).
    fn cas(
        &self,
        key: &str,
        expected: Option<&[u8]>,
        new_data: &[u8],
        grant: Option<&Grant>,
    ) -> Result<bool>;

    /// Remove `key` if present (idempotent when already absent).
    fn remove(&self, key: &str, grant: Option<&Grant>) -> Result<()>;

    /// Return the local filesystem path of `key` if directly addressable and present
    /// (`#[cfg(feature = "fs")]`).
    #[cfg(feature = "fs")]
    fn local_path(&self, key: &str) -> Result<Option<PathBuf>> {
        let _ = key;
        Ok(None)
    }
}

#[cfg(all(test, feature = "fs"))]
pub(crate) use Tier as TierBackend;

pub(crate) fn checked_range_len(offset: u64, length: u64) -> Result<usize> {
    if length == 0 {
        return Ok(0);
    }
    offset
        .checked_add(length - 1)
        .and_then(|_| usize::try_from(length).ok())
        .ok_or_else(|| {
            StoreError::format(
                FormatErrorKind::OutOfRange,
                format!("range ({offset}, {length}) overflows bounds"),
            )
        })
}

#[cfg(all(test, feature = "fs"))]
thread_local! {
    /// How many ranges of files this thread read through [`LocalTier`].
    pub(crate) static RANGE_READS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

/// Filesystem-backed [`Tier`] built on [`livery_os`] atomic staging and shared
/// random-offset `pread` / `seek_read` handles (`#[cfg(feature = "fs")]`).
#[cfg(feature = "fs")]
#[derive(Clone, Debug)]
pub struct LocalTier {
    root: PathBuf,
    durability: DurabilityMode,
    capabilities: TierCapabilities,
    write_lock: Arc<Mutex<()>>,
}

#[cfg(all(feature = "fs", test))]
pub(crate) type LocalTierBackend = LocalTier;

#[cfg(feature = "fs")]
impl LocalTier {
    /// Construct a [`LocalTier`] rooted at `root`.
    pub fn new(root: impl Into<PathBuf>, durability: DurabilityMode, network_fs: bool) -> Self {
        Self {
            root: root.into(),
            durability,
            capabilities: TierCapabilities {
                random_read: true,
                conditional_put: true,
                cas: true,
                list_prefix: true,
                local_path: true,
                network_fs,
            },
            write_lock: Arc::new(Mutex::new(())),
        }
    }

    /// Borrow the backend's root directory path.
    #[inline]
    pub fn root(&self) -> &Path {
        &self.root
    }

    /// Return the configured [`DurabilityMode`].
    #[inline]
    pub const fn durability(&self) -> DurabilityMode {
        self.durability
    }

    fn target(&self, key: &str) -> Result<PathBuf> {
        validate_tier_key(key)?;
        let mut out = self.root.clone();
        for seg in key.split('/') {
            out.push(seg);
        }
        Ok(out)
    }

    /// Atomically move an already-flushed staging file `src_staging` into `key`.
    ///
    /// When `if_none_match` is `true` and `key` already exists with matching byte length,
    /// unlinks `src_staging` and returns `Ok(false)`. If `key` exists with a different
    /// (truncated/corrupt) byte length, replaces it atomically and returns `Ok(true)`.
    ///
    /// The file gets the current time as its modification time. Sweep and compact take that
    /// for the time at which it was stored, and a batch can have written it long before.
    pub(crate) fn place_file(
        &self,
        src_staging: &Path,
        key: &str,
        if_none_match: bool,
    ) -> Result<bool> {
        let _guard = self.write_lock.lock().expect("local tier write mutex");
        let target = self.target(key)?;
        let parent = target
            .parent()
            .expect("validated relative tier key under root has parent");
        io_at(fs::create_dir_all(parent), "create_dir_all", parent)?;
        io_at(
            fs::OpenOptions::new()
                .write(true)
                .open(src_staging)
                .and_then(|file| file.set_modified(std::time::SystemTime::now())),
            "touch_staging",
            src_staging,
        )?;
        if if_none_match
            && let Ok(existing_meta) = fs::metadata(&target)
            && existing_meta.is_file()
        {
            let staged_len = io_at(fs::metadata(src_staging), "stat_staging", src_staging)?.len();
            if existing_meta.len() == staged_len {
                let _ = unlink_retry(src_staging)?;
                return Ok(false);
            }
            replace_atomic(src_staging, &target)?;
            return Ok(true);
        }
        replace_atomic(src_staging, &target)?;
        Ok(true)
    }

    /// A stat cache only saves reading files again, and one that a power loss damaged is
    /// built again. The unpacked copy of an object is verified each time it is used, and made
    /// again when it is damaged. So neither is ever flushed. A writer lease is: a sweep
    /// refuses to run while there is one that it cannot read.
    pub(crate) fn durability_of(&self, key: &str) -> Durability {
        if key.starts_with("index/stat/") || key.starts_with("index/extracted/") {
            return Durability::Os;
        }
        self.durability.to_os_durability()
    }
}

#[cfg(feature = "fs")]
pub(crate) fn io_at<T>(res: io::Result<T>, op: &'static str, path: &Path) -> Result<T> {
    res.map_err(|err| StoreError::io(op, path, err))
}

#[cfg(feature = "fs")]
fn map_missing_os_err(key: &str, err: OsError) -> StoreError {
    match err {
        OsError::Io { ref source, .. } if source.kind() == io::ErrorKind::NotFound => {
            StoreError::MissingObject {
                message: format!("object {key:?} is absent"),
            }
        }
        OsError::ShortRead {
            offset,
            expected,
            actual,
        } => StoreError::Integrity {
            message: format!("short range read for {key:?} at {offset}: {actual} != {expected}"),
        },
        other => StoreError::from(other),
    }
}

#[cfg(feature = "fs")]
pub(crate) fn os_str_to_utf8<'a>(name: &'a std::ffi::OsStr, child_path: &Path) -> Result<&'a str> {
    match name.to_str() {
        Some(s) => Ok(s),
        None => Err(StoreError::format(
            FormatErrorKind::InvalidUtf8,
            format!("path {} is not valid UTF-8", child_path.display()),
        )),
    }
}

#[cfg(feature = "fs")]
pub(crate) fn read_dir_optional(dir: &Path) -> Result<Option<fs::ReadDir>> {
    match fs::read_dir(dir) {
        Ok(rd) => Ok(Some(rd)),
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(err) => Err(StoreError::io("read_dir", dir, err)),
    }
}

#[cfg(feature = "fs")]
pub(crate) fn lstat_optional(path: &Path) -> Result<Option<fs::Metadata>> {
    match fs::symlink_metadata(path) {
        Ok(m) => Ok(Some(m)),
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(err) => Err(StoreError::io("lstat", path, err)),
    }
}

#[cfg(feature = "fs")]
impl Tier for LocalTier {
    #[inline]
    fn capabilities(&self) -> TierCapabilities {
        self.capabilities
    }

    fn get(&self, key: &str, _grant: Option<&Grant>) -> Result<Vec<u8>> {
        let target = self.target(key)?;
        read_bytes_retry(&target).map_err(|err| map_missing_os_err(key, err))
    }

    fn get_at_most(&self, key: &str, max_len: u64, grant: Option<&Grant>) -> Result<Vec<u8>> {
        if self.head(key, grant)?.size() > max_len {
            return Err(too_long_error(&format!("object {key:?}"), max_len));
        }
        self.get(key, grant)
    }

    fn get_range(
        &self,
        key: &str,
        offset: u64,
        length: u64,
        _grant: Option<&Grant>,
    ) -> Result<Vec<u8>> {
        #[cfg(test)]
        RANGE_READS.with(|n| n.set(n.get() + 1));
        let target = self.target(key)?;
        let len_usize = checked_range_len(offset, length)?;
        let file = open_readonly_shared(&target).map_err(|err| map_missing_os_err(key, err))?;
        if len_usize == 0 {
            return Ok(Vec::new());
        }
        let mut buf = vec![0u8; len_usize];
        read_exact_at(&file, offset, &mut buf).map_err(|err| map_missing_os_err(key, err))?;
        Ok(buf)
    }

    fn head(&self, key: &str, _grant: Option<&Grant>) -> Result<ObjectMeta> {
        let target = self.target(key)?;
        match fs::metadata(&target) {
            Ok(meta) if meta.is_file() => Ok(ObjectMeta::new(key, meta.len())),
            Ok(_) => Err(StoreError::MissingObject {
                message: format!("object {key:?} is absent"),
            }),
            Err(err) if err.kind() == io::ErrorKind::NotFound => Err(StoreError::MissingObject {
                message: format!("object {key:?} is absent"),
            }),
            Err(err) => Err(StoreError::io("stat", target, err)),
        }
    }

    fn list(&self, prefix: &str, _grant: Option<&Grant>) -> Result<Vec<ObjectMeta>> {
        if !prefix.is_empty() {
            validate_tier_key(prefix.trim_end_matches('/'))?;
        }
        let mut found = Vec::new();
        let mut stack = vec![(self.root.clone(), String::new())];
        while let Some((dir, rel_prefix)) = stack.pop() {
            if let Some(rd) = read_dir_optional(&dir)? {
                for entry_res in rd {
                    let entry = io_at(entry_res, "read_dir_entry", &dir)?;
                    let file_name = entry.file_name();
                    let child_path = entry.path();
                    let name_str = os_str_to_utf8(&file_name, &child_path)?;
                    if name_str.starts_with('.') && name_str.ends_with(".part") {
                        continue;
                    }
                    let rel_key = if rel_prefix.is_empty() {
                        name_str.to_owned()
                    } else {
                        format!("{rel_prefix}/{name_str}")
                    };
                    let _ = lstat_optional(&child_path)?.map(|meta| {
                        if meta.is_dir() {
                            let dir_prefix = format!("{rel_key}/");
                            if prefix.is_empty()
                                || dir_prefix.starts_with(prefix)
                                || prefix.starts_with(&dir_prefix)
                            {
                                stack.push((child_path, rel_key));
                            }
                        } else if meta.is_file() && rel_key.starts_with(prefix) {
                            found.push(ObjectMeta::new(rel_key, meta.len()));
                        }
                    });
                }
            }
        }
        found.sort_by(|a, b| a.key.cmp(&b.key));
        Ok(found)
    }

    fn put(
        &self,
        key: &str,
        data: &[u8],
        if_none_match: bool,
        _grant: Option<&Grant>,
    ) -> Result<bool> {
        let target = self.target(key)?;
        let durability = self.durability_of(key);
        let expected_len = data.len() as u64;
        let _guard = self.write_lock.lock().expect("local tier write mutex");
        let mut staged = AtomicFile::new(&target, durability)?;
        let staging_path = staged.staging_path().to_path_buf();
        io_at(staged.write_all(data), "write_staging", &staging_path)?;
        if if_none_match {
            if staged.commit_if_absent()? {
                return Ok(true);
            }
            if let Ok(meta) = fs::metadata(&target)
                && meta.is_file()
                && meta.len() == expected_len
            {
                return Ok(false);
            }
            let mut heal = AtomicFile::new(&target, durability)?;
            let heal_path = heal.staging_path().to_path_buf();
            io_at(heal.write_all(data), "write_staging", &heal_path)?;
            heal.commit()?;
            return Ok(true);
        }
        staged.commit()?;
        Ok(true)
    }

    fn cas(
        &self,
        key: &str,
        expected: Option<&[u8]>,
        new_data: &[u8],
        _grant: Option<&Grant>,
    ) -> Result<bool> {
        let target = self.target(key)?;
        let _guard = self.write_lock.lock().expect("local tier write mutex");
        let current = match read_bytes_retry(&target) {
            Ok(bytes) => Some(bytes),
            Err(OsError::Io { ref source, .. }) if source.kind() == io::ErrorKind::NotFound => None,
            Err(other) => return Err(StoreError::from(other)),
        };
        if current.as_deref() != expected {
            return Ok(false);
        }
        let mut staged = AtomicFile::new(&target, self.durability.to_os_durability())?;
        let staging_path = staged.staging_path().to_path_buf();
        io_at(staged.write_all(new_data), "write_staging", &staging_path)?;
        staged.commit()?;
        Ok(true)
    }

    fn remove(&self, key: &str, _grant: Option<&Grant>) -> Result<()> {
        let target = self.target(key)?;
        let _guard = self.write_lock.lock().expect("local tier write mutex");
        let _ = unlink_retry(&target)?;
        Ok(())
    }

    fn local_path(&self, key: &str) -> Result<Option<PathBuf>> {
        let target = self.target(key)?;
        Ok(target.exists().then_some(target))
    }
}

/// Unseeded read or byte-range hole miss captured by [`MemoryTier::take_missing_reads`]
/// during a Sans-IO replay step.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub struct TierReadRequest {
    /// Slash-separated tier object key that missed.
    pub key: String,
    /// `None` when the full object (`get` or unseeded `head`) was requested, or
    /// `Some((offset, length))` when a specific byte range missed.
    pub range: Option<(u64, u64)>,
}

/// Mutation recorded by [`MemoryTier::take_writes`] so an async JS / Cloudflare Worker host
/// can flush dirty state to R2, OPFS, or IndexedDB after a synchronous `Store` step.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum TierWrite {
    /// [`Tier::put`] wrote `data` at `key`.
    Put {
        /// Slash-separated tier object key.
        key: String,
        /// Payload bytes written.
        data: Vec<u8>,
        /// Whether `if_none_match` was requested.
        if_none_match: bool,
    },
    /// [`Tier::cas`] atomically swapped `key` from `expected` to `new_data`.
    Cas {
        /// Slash-separated tier object key.
        key: String,
        /// Expected prior bytes (`None` if key was absent).
        expected: Option<Vec<u8>>,
        /// New payload bytes written.
        new_data: Vec<u8>,
    },
    /// [`Tier::remove`] removed `key`.
    Remove {
        /// Slash-separated tier object key.
        key: String,
    },
}

#[derive(Clone, Debug)]
enum MemoryEntry {
    Full(Vec<u8>),
    Sparse {
        total_size: u64,
        /// Strictly sorted, non-overlapping, coalesced `(offset, bytes)` extents.
        extents: Vec<(u64, Vec<u8>)>,
    },
}

impl MemoryEntry {
    fn total_size(&self) -> u64 {
        match self {
            Self::Full(b) => b.len() as u64,
            Self::Sparse { total_size, .. } => *total_size,
        }
    }

    fn as_full(&self) -> Option<&[u8]> {
        match self {
            Self::Full(b) => Some(b.as_slice()),
            Self::Sparse {
                total_size,
                extents,
            } => {
                if *total_size == 0 {
                    return Some(&[]);
                }
                if extents.len() == 1
                    && extents[0].0 == 0
                    && extents[0].1.len() as u64 == *total_size
                {
                    return Some(extents[0].1.as_slice());
                }
                None
            }
        }
    }
}

fn merge_sparse_extent(extents: &mut Vec<(u64, Vec<u8>)>, offset: u64, data: Vec<u8>) {
    if data.is_empty() {
        return;
    }
    let mut new_start = offset;
    let mut new_end = offset + (data.len() as u64);
    let mut merged = data;
    let mut out = Vec::with_capacity(extents.len() + 1);
    let mut inserted = false;

    for (e_off, e_data) in extents.drain(..) {
        let e_end = e_off + (e_data.len() as u64);
        if e_end < new_start {
            out.push((e_off, e_data));
        } else if e_off > new_end {
            if !inserted {
                out.push((new_start, std::mem::take(&mut merged)));
                inserted = true;
            }
            out.push((e_off, e_data));
        } else {
            let comb_start = new_start.min(e_off);
            let comb_end = new_end.max(e_end);
            let comb_len = usize::try_from(comb_end - comb_start).expect("extent fits usize");
            let mut buf = vec![0u8; comb_len];
            let old_rel = (e_off - comb_start) as usize;
            buf[old_rel..old_rel + e_data.len()].copy_from_slice(&e_data);
            let new_rel = (new_start - comb_start) as usize;
            buf[new_rel..new_rel + merged.len()].copy_from_slice(&merged);
            new_start = comb_start;
            new_end = comb_end;
            merged = buf;
        }
    }
    if !inserted {
        out.push((new_start, merged));
    }
    *extents = out;
}

#[derive(Default)]
struct MemoryState {
    entries: BTreeMap<String, MemoryEntry>,
    missing_reads: Vec<TierReadRequest>,
    writes: Vec<TierWrite>,
}

/// Thread-safe in-memory [`Tier`] with Sans-IO sparse range seeding, demand-paging miss
/// capture, and dirty-write journaling for `wasm32` / Cloudflare Workers / unit tests.
pub struct MemoryTier {
    capabilities: TierCapabilities,
    state: Mutex<MemoryState>,
}

impl Default for MemoryTier {
    fn default() -> Self {
        Self::new()
    }
}

impl fmt::Debug for MemoryTier {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("MemoryTier")
            .field("capabilities", &self.capabilities)
            .finish_non_exhaustive()
    }
}

impl MemoryTier {
    /// Construct an empty [`MemoryTier`] with default in-memory capabilities.
    pub fn new() -> Self {
        Self::with_capabilities(TierCapabilities::default())
    }

    /// Construct an empty [`MemoryTier`] with explicit `capabilities`.
    pub fn with_capabilities(capabilities: TierCapabilities) -> Self {
        Self {
            capabilities,
            state: Mutex::new(MemoryState::default()),
        }
    }

    /// Pre-populate `key` with complete `data` without recording a [`TierWrite`].
    pub fn seed(&self, key: &str, data: impl Into<Vec<u8>>) -> Result<()> {
        validate_tier_key(key)?;
        let mut st = self.state.lock().expect("memory tier mutex");
        st.entries
            .insert(key.to_owned(), MemoryEntry::Full(data.into()));
        Ok(())
    }

    /// Pre-populate a sparse byte span `[offset, offset + data.len())` inside `key` of
    /// `total_size` bytes without allocating a `total_size` buffer or recording a
    /// [`TierWrite`].
    ///
    /// Adjacent or overlapping extents coalesce automatically.
    pub fn seed_range(&self, key: &str, offset: u64, total_size: u64, data: Vec<u8>) -> Result<()> {
        validate_tier_key(key)?;
        let end = offset.checked_add(data.len() as u64).ok_or_else(|| {
            StoreError::format(
                FormatErrorKind::OutOfRange,
                format!("seed_range ({offset}, {}) overflows u64", data.len()),
            )
        })?;
        if end > total_size {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                format!("seed_range [{offset}..{end}) exceeds total_size {total_size} for {key:?}"),
            ));
        }
        let mut st = self.state.lock().expect("memory tier mutex");
        match st.entries.get_mut(key) {
            Some(MemoryEntry::Full(existing)) => {
                if existing.len() as u64 != total_size {
                    return Err(StoreError::format(
                        FormatErrorKind::SizeMismatch,
                        format!(
                            "seed_range total_size {total_size} disagrees with existing {} for {key:?}",
                            existing.len()
                        ),
                    ));
                }
                let start = usize::try_from(offset).expect("validated offset fits existing");
                existing[start..start + data.len()].copy_from_slice(&data);
            }
            Some(MemoryEntry::Sparse {
                total_size: prev_total,
                extents,
            }) => {
                if *prev_total != total_size {
                    return Err(StoreError::format(
                        FormatErrorKind::SizeMismatch,
                        format!(
                            "seed_range total_size {total_size} disagrees with existing {prev_total} for {key:?}"
                        ),
                    ));
                }
                merge_sparse_extent(extents, offset, data);
            }
            None => {
                let mut extents = Vec::new();
                merge_sparse_extent(&mut extents, offset, data);
                st.entries.insert(
                    key.to_owned(),
                    MemoryEntry::Sparse {
                        total_size,
                        extents,
                    },
                );
            }
        }
        Ok(())
    }

    /// Drain and return all unseeded key/range misses captured since the last call.
    pub fn take_missing_reads(&self) -> Vec<TierReadRequest> {
        let mut st = self.state.lock().expect("memory tier mutex");
        std::mem::take(&mut st.missing_reads)
    }

    /// Drain and return all dirty mutations (`Put`, `Cas`, `Remove`) recorded since the
    /// last call.
    pub fn take_writes(&self) -> Vec<TierWrite> {
        let mut st = self.state.lock().expect("memory tier mutex");
        std::mem::take(&mut st.writes)
    }
}

impl Tier for MemoryTier {
    #[inline]
    fn capabilities(&self) -> TierCapabilities {
        self.capabilities
    }

    fn get(&self, key: &str, _grant: Option<&Grant>) -> Result<Vec<u8>> {
        validate_tier_key(key)?;
        let mut st = self.state.lock().expect("memory tier mutex");
        if let Some(entry) = st.entries.get(key)
            && let Some(full) = entry.as_full()
        {
            return Ok(full.to_vec());
        }
        st.missing_reads.push(TierReadRequest {
            key: key.to_owned(),
            range: None,
        });
        Err(StoreError::MissingObject {
            message: format!("object {key:?} is absent"),
        })
    }

    fn get_range(
        &self,
        key: &str,
        offset: u64,
        length: u64,
        _grant: Option<&Grant>,
    ) -> Result<Vec<u8>> {
        validate_tier_key(key)?;
        let len_usize = checked_range_len(offset, length)?;
        let mut st = self.state.lock().expect("memory tier mutex");
        let Some(entry) = st.entries.get(key) else {
            st.missing_reads.push(TierReadRequest {
                key: key.to_owned(),
                range: Some((offset, length)),
            });
            return Err(StoreError::MissingObject {
                message: format!("object {key:?} is absent"),
            });
        };
        let total = entry.total_size();
        if len_usize == 0 {
            return Ok(Vec::new());
        }
        if offset >= total || total - offset < length {
            let actual = total.saturating_sub(offset);
            return Err(StoreError::Integrity {
                message: format!(
                    "short range read for {key:?} at {offset}: {actual} != {len_usize}"
                ),
            });
        }
        match entry {
            MemoryEntry::Full(data) => {
                let start = offset as usize;
                Ok(data[start..start + len_usize].to_vec())
            }
            MemoryEntry::Sparse { extents, .. } => {
                let want_end = offset + length;
                for (e_off, e_data) in extents {
                    let e_end = *e_off + (e_data.len() as u64);
                    if *e_off <= offset && want_end <= e_end {
                        let rel = (offset - *e_off) as usize;
                        return Ok(e_data[rel..rel + len_usize].to_vec());
                    }
                }
                st.missing_reads.push(TierReadRequest {
                    key: key.to_owned(),
                    range: Some((offset, length)),
                });
                Err(StoreError::MissingObject {
                    message: format!(
                        "range [{offset}..{want_end}) of sparse object {key:?} is unseeded"
                    ),
                })
            }
        }
    }

    fn head(&self, key: &str, _grant: Option<&Grant>) -> Result<ObjectMeta> {
        validate_tier_key(key)?;
        let mut st = self.state.lock().expect("memory tier mutex");
        let Some(entry) = st.entries.get(key) else {
            if !key.ends_with(".tombstone") && key != crate::manifest::MANIFEST_NAME {
                let range = key.ends_with(".pack").then_some((0, 16));
                st.missing_reads.push(TierReadRequest {
                    key: key.to_owned(),
                    range,
                });
            }
            return Err(StoreError::MissingObject {
                message: format!("object {key:?} is absent"),
            });
        };
        Ok(ObjectMeta::new(key, entry.total_size()))
    }

    fn list(&self, prefix: &str, _grant: Option<&Grant>) -> Result<Vec<ObjectMeta>> {
        if !self.capabilities.list_prefix {
            return Err(StoreError::PolicyDenied {
                status: None,
                message: "memory tier list_prefix capability is disabled".to_owned(),
            });
        }
        if !prefix.is_empty() {
            validate_tier_key(prefix.trim_end_matches('/'))?;
        }
        let st = self.state.lock().expect("memory tier mutex");
        Ok(st
            .entries
            .iter()
            .filter(|(k, _)| k.starts_with(prefix))
            .map(|(k, v)| ObjectMeta::new(k.clone(), v.total_size()))
            .collect())
    }

    fn put(
        &self,
        key: &str,
        data: &[u8],
        if_none_match: bool,
        _grant: Option<&Grant>,
    ) -> Result<bool> {
        validate_tier_key(key)?;
        if if_none_match && !self.capabilities.conditional_put {
            return Err(StoreError::PolicyDenied {
                status: None,
                message: "memory tier conditional_put capability is disabled".to_owned(),
            });
        }
        let mut st = self.state.lock().expect("memory tier mutex");
        if if_none_match && st.entries.contains_key(key) {
            return Ok(false);
        }
        let vec_data = data.to_vec();
        st.entries
            .insert(key.to_owned(), MemoryEntry::Full(vec_data.clone()));
        st.writes.push(TierWrite::Put {
            key: key.to_owned(),
            data: vec_data,
            if_none_match,
        });
        Ok(true)
    }

    fn cas(
        &self,
        key: &str,
        expected: Option<&[u8]>,
        new_data: &[u8],
        _grant: Option<&Grant>,
    ) -> Result<bool> {
        validate_tier_key(key)?;
        if !self.capabilities.cas {
            return Err(StoreError::PolicyDenied {
                status: None,
                message: "memory tier cas capability is disabled".to_owned(),
            });
        }
        let mut st = self.state.lock().expect("memory tier mutex");
        let current = match st.entries.get(key) {
            None => None,
            Some(entry) => match entry.as_full() {
                Some(bytes) => Some(bytes),
                None => {
                    st.missing_reads.push(TierReadRequest {
                        key: key.to_owned(),
                        range: None,
                    });
                    return Err(StoreError::MissingObject {
                        message: format!("cannot CAS partially seeded sparse object {key:?}"),
                    });
                }
            },
        };
        if current != expected {
            return Ok(false);
        }
        let exp_owned = expected.map(<[u8]>::to_vec);
        let next_owned = new_data.to_vec();
        st.entries
            .insert(key.to_owned(), MemoryEntry::Full(next_owned.clone()));
        st.writes.push(TierWrite::Cas {
            key: key.to_owned(),
            expected: exp_owned,
            new_data: next_owned,
        });
        Ok(true)
    }

    fn remove(&self, key: &str, _grant: Option<&Grant>) -> Result<()> {
        validate_tier_key(key)?;
        let mut st = self.state.lock().expect("memory tier mutex");
        st.entries.remove(key);
        st.writes.push(TierWrite::Remove {
            key: key.to_owned(),
        });
        Ok(())
    }
}

/// Fault variant injectable into [`FakeTier`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum InjectedFault {
    /// Simulate HTTP 401/403/451 access denial (`"policy_denied"`).
    PolicyDenied {
        /// Optional HTTP status code (`401`, `403`, or `451`).
        status: Option<u16>,
        /// Diagnostic message.
        message: String,
    },
    /// Simulate transport timeout or connection error (`"source_unavailable"`).
    Unreachable {
        /// Diagnostic message.
        message: String,
    },
    /// Simulate checksum/corruption refusal (`"digest_mismatch"`).
    Integrity {
        /// Diagnostic message.
        message: String,
    },
    /// Simulate 404 / missing key (`"object_missing"`).
    Missing {
        /// Diagnostic message.
        message: String,
    },
}

impl InjectedFault {
    fn to_error(&self) -> StoreError {
        match self {
            Self::PolicyDenied { status, message } => StoreError::PolicyDenied {
                status: *status,
                message: message.clone(),
            },
            Self::Unreachable { message } => StoreError::Unreachable {
                status: None,
                message: message.clone(),
            },
            Self::Integrity { message } => StoreError::Integrity {
                message: message.clone(),
            },
            Self::Missing { message } => StoreError::MissingObject {
                message: message.clone(),
            },
        }
    }
}

/// Snapshot of operation counts recorded by [`FakeTier`].
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq)]
pub struct FakeTierStats {
    /// Number of `get` calls.
    pub gets: u64,
    /// Number of `get_range` calls.
    pub range_gets: u64,
    /// Number of `head` calls.
    pub heads: u64,
    /// Number of `put` calls.
    pub puts: u64,
    /// Number of `cas` calls.
    pub cas: u64,
    /// Number of `remove` calls.
    pub removes: u64,
}

#[derive(Default)]
struct FakeOverlay {
    faults: BTreeMap<String, InjectedFault>,
    torn_ranges: BTreeSet<String>,
    stats: FakeTierStats,
    last_grants: Vec<Option<Grant>>,
}

/// Programmable thread-safe in-memory [`Tier`] wrapping [`MemoryTier`] with fault
/// injection, torn-range simulation, grant recording, and operation counters.
pub struct FakeTier {
    memory: MemoryTier,
    overlay: Mutex<FakeOverlay>,
}

#[cfg(all(test, feature = "fs"))]
pub(crate) type FakeTierBackend = FakeTier;

impl Default for FakeTier {
    fn default() -> Self {
        Self::new(TierCapabilities::default())
    }
}

impl fmt::Debug for FakeTier {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("FakeTier")
            .field("capabilities", &self.memory.capabilities())
            .finish_non_exhaustive()
    }
}

impl FakeTier {
    /// Construct an empty [`FakeTier`] with `capabilities`.
    pub fn new(capabilities: TierCapabilities) -> Self {
        Self {
            memory: MemoryTier::with_capabilities(capabilities),
            overlay: Mutex::new(FakeOverlay::default()),
        }
    }

    /// Borrow the underlying [`MemoryTier`] for Sans-IO seeding or inspection.
    #[inline]
    pub const fn memory(&self) -> &MemoryTier {
        &self.memory
    }

    /// Inject a fault triggered whenever `key` is accessed.
    pub fn inject_fault(&self, key: impl Into<String>, fault: InjectedFault) {
        let mut st = self.overlay.lock().expect("fake tier mutex");
        st.faults.insert(key.into(), fault);
    }

    /// Clear any injected fault for `key`.
    pub fn clear_fault(&self, key: &str) {
        let mut st = self.overlay.lock().expect("fake tier mutex");
        st.faults.remove(key);
    }

    /// Convenience helper injecting an HTTP `status` (`403` etc.) policy denial on `key`.
    pub fn inject_policy_denied(&self, key: impl Into<String>, status: u16) {
        let k = key.into();
        let msg = format!("HTTP {status} denied access to {k:?}");
        self.inject_fault(
            k,
            InjectedFault::PolicyDenied {
                status: Some(status),
                message: msg,
            },
        );
    }

    /// Mark `key` so `get_range` truncates 1 byte to simulate a torn network read.
    pub fn mark_torn_range(&self, key: impl Into<String>) {
        let mut st = self.overlay.lock().expect("fake tier mutex");
        st.torn_ranges.insert(key.into());
    }

    /// Return a snapshot of operation counters.
    pub fn stats(&self) -> FakeTierStats {
        self.overlay.lock().expect("fake tier mutex").stats
    }

    /// Return a copy of all grants observed across operations.
    pub fn recorded_grants(&self) -> Vec<Option<Grant>> {
        self.overlay
            .lock()
            .expect("fake tier mutex")
            .last_grants
            .clone()
    }
}

fn check_fake_fault(st: &mut FakeOverlay, key: &str, grant: Option<&Grant>) -> Result<()> {
    st.last_grants.push(grant.cloned());
    if let Some(fault) = st.faults.get(key) {
        return Err(fault.to_error());
    }
    Ok(())
}

impl Tier for FakeTier {
    #[inline]
    fn capabilities(&self) -> TierCapabilities {
        self.memory.capabilities()
    }

    fn get(&self, key: &str, grant: Option<&Grant>) -> Result<Vec<u8>> {
        validate_tier_key(key)?;
        {
            let mut st = self.overlay.lock().expect("fake tier mutex");
            st.stats.gets += 1;
            check_fake_fault(&mut st, key, grant)?;
        }
        self.memory.get(key, grant)
    }

    fn get_range(
        &self,
        key: &str,
        offset: u64,
        length: u64,
        grant: Option<&Grant>,
    ) -> Result<Vec<u8>> {
        validate_tier_key(key)?;
        let len_usize = checked_range_len(offset, length)?;
        let torn = {
            let mut st = self.overlay.lock().expect("fake tier mutex");
            st.stats.range_gets += 1;
            check_fake_fault(&mut st, key, grant)?;
            st.torn_ranges.contains(key)
        };
        let mut chunk = self.memory.get_range(key, offset, length, grant)?;
        if torn && !chunk.is_empty() {
            chunk.pop();
        }
        if chunk.len() != len_usize {
            return Err(StoreError::Integrity {
                message: format!(
                    "short range read for {key:?} at {offset}: {} != {len_usize}",
                    chunk.len()
                ),
            });
        }
        Ok(chunk)
    }

    fn head(&self, key: &str, grant: Option<&Grant>) -> Result<ObjectMeta> {
        validate_tier_key(key)?;
        {
            let mut st = self.overlay.lock().expect("fake tier mutex");
            st.stats.heads += 1;
            check_fake_fault(&mut st, key, grant)?;
        }
        self.memory.head(key, grant)
    }

    fn list(&self, prefix: &str, grant: Option<&Grant>) -> Result<Vec<ObjectMeta>> {
        {
            let mut st = self.overlay.lock().expect("fake tier mutex");
            check_fake_fault(&mut st, prefix, grant)?;
        }
        self.memory.list(prefix, grant)
    }

    fn put(
        &self,
        key: &str,
        data: &[u8],
        if_none_match: bool,
        grant: Option<&Grant>,
    ) -> Result<bool> {
        validate_tier_key(key)?;
        {
            let mut st = self.overlay.lock().expect("fake tier mutex");
            st.stats.puts += 1;
            check_fake_fault(&mut st, key, grant)?;
        }
        self.memory.put(key, data, if_none_match, grant)
    }

    fn cas(
        &self,
        key: &str,
        expected: Option<&[u8]>,
        new_data: &[u8],
        grant: Option<&Grant>,
    ) -> Result<bool> {
        validate_tier_key(key)?;
        {
            let mut st = self.overlay.lock().expect("fake tier mutex");
            st.stats.cas += 1;
            check_fake_fault(&mut st, key, grant)?;
        }
        self.memory.cas(key, expected, new_data, grant)
    }

    fn remove(&self, key: &str, grant: Option<&Grant>) -> Result<()> {
        validate_tier_key(key)?;
        {
            let mut st = self.overlay.lock().expect("fake tier mutex");
            st.stats.removes += 1;
            check_fake_fault(&mut st, key, grant)?;
        }
        self.memory.remove(key, grant)
    }
}
