//! Synchronous `ureq` + `rustls` HTTP/HTTPS tier backend, remote sources, and redirect-safe
//! URL fetching (`#[cfg(feature = "http")]`).

use std::collections::HashMap;
use std::fmt;
use std::io::{self, Read};
use std::sync::Mutex;
use std::time::Duration;

use crate::error::{Result, StoreError};
use crate::manifest::{MANIFEST_NAME, MAX_MANIFEST_BYTES, Manifest};
use crate::records::TierListing;
use crate::tier::{
    DEFAULT_COALESCE_GAP, DEFAULT_MAX_SOURCE_OBJECT_BYTES, Grant, ObjectMeta, ParsedHttpUrl, Tier,
    TierCapabilities, checked_range_len, coalesce_ranges, filter_redirect_headers, too_long_error,
    validate_tier_key,
};

/// Maximum number of HTTP redirects followed before refusing the chain (`5`).
pub const MAX_HTTP_REDIRECTS: usize = 5;
/// Default connect and transfer timeout (`10` seconds) for [`HttpTier`].
pub const DEFAULT_HTTP_TIER_TIMEOUT: Duration = Duration::from_secs(10);

/// Times that one request is sent before its failure is reported.
const MAX_ATTEMPTS: u32 = 3;
/// Wait before the second attempt. Each later wait is four times as long.
const FIRST_RETRY_DELAY: Duration = Duration::from_millis(100);
/// Longest wait between two attempts, whatever `Retry-After` asks for.
const MAX_RETRY_DELAY: Duration = Duration::from_secs(5);
/// Most bytes read from a reply whose body is not used, so the connection can be reused.
const MAX_DRAINED_BYTES: u64 = 64 * 1024;

/// Why one attempt at a request failed.
enum AttemptError {
    /// Another attempt can succeed. `after` is the wait that the server asked for.
    Transient {
        error: StoreError,
        after: Option<Duration>,
    },
    Final(StoreError),
}

impl From<StoreError> for AttemptError {
    fn from(error: StoreError) -> Self {
        Self::Final(error)
    }
}

type AttemptResult<T> = std::result::Result<T, AttemptError>;

/// Run `attempt` until it succeeds, fails for good, or has run [`MAX_ATTEMPTS`] times.
fn with_retries<T>(mut attempt: impl FnMut() -> AttemptResult<T>) -> Result<T> {
    let mut delay = FIRST_RETRY_DELAY;
    let mut attempts = 1;
    loop {
        let (error, after) = match attempt() {
            Ok(value) => return Ok(value),
            Err(AttemptError::Final(error)) => return Err(error),
            Err(AttemptError::Transient { error, after }) => (error, after),
        };
        if attempts == MAX_ATTEMPTS {
            return Err(error);
        }
        attempts += 1;
        std::thread::sleep(after.unwrap_or(delay).min(MAX_RETRY_DELAY));
        delay *= 4;
    }
}

/// Classify a failure to get a response. A timeout already waited as long as the caller
/// allows, so it is final.
fn request_error(err: &ureq::Error, context: &str) -> AttemptError {
    let error = StoreError::Unreachable {
        status: None,
        message: format!("{context}: {err}"),
    };
    match err {
        ureq::Error::Io(_) | ureq::Error::ConnectionFailed | ureq::Error::HostNotFound => {
            AttemptError::Transient { error, after: None }
        }
        _ => AttemptError::Final(error),
    }
}

/// Classify a failure to read a body.
fn body_error(err: &io::Error, context: &str) -> AttemptError {
    let error = StoreError::Unreachable {
        status: None,
        message: format!("{context}: {err}"),
    };
    let inner = err.get_ref().and_then(|e| e.downcast_ref::<ureq::Error>());
    if matches!(inner, Some(ureq::Error::Timeout(_))) {
        return AttemptError::Final(error);
    }
    AttemptError::Transient { error, after: None }
}

/// Classify a status that carries no object.
fn status_error(status: u16, headers: &[(String, String)], message: String) -> AttemptError {
    let error = StoreError::Unreachable {
        status: Some(status),
        message,
    };
    if !matches!(status, 429 | 503) {
        return AttemptError::Final(error);
    }
    let after = header_value(headers, "retry-after")
        .and_then(|v| v.trim().parse().ok())
        .map(Duration::from_secs);
    AttemptError::Transient { error, after }
}

fn header_value<'h>(headers: &'h [(String, String)], lower_name: &str) -> Option<&'h str> {
    headers
        .iter()
        .find(|(k, _)| k == lower_name)
        .map(|(_, v)| v.as_str())
}

fn lowercase_headers<B>(resp: &ureq::http::Response<B>) -> Vec<(String, String)> {
    resp.headers()
        .iter()
        .filter_map(|(k, v)| {
            v.to_str()
                .ok()
                .map(|val| (k.as_str().to_ascii_lowercase(), val.to_owned()))
        })
        .collect()
}

fn is_redirect_status(status: u16) -> bool {
    matches!(status, 301 | 302 | 303 | 307 | 308)
}

fn is_policy_denied_status(status: u16) -> bool {
    matches!(status, 401 | 403 | 451)
}

/// HTTP request verb accepted by [`fetch_url`].
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum HttpMethod {
    /// `GET` request.
    #[default]
    Get,
    /// `HEAD` request.
    Head,
}

impl HttpMethod {
    /// Return the uppercase HTTP verb (`"GET"` or `"HEAD"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Get => "GET",
            Self::Head => "HEAD",
        }
    }
}

impl fmt::Display for HttpMethod {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Open HTTP `200` response stream returned by [`fetch_url`].
pub struct FetchedResponse {
    status: u16,
    headers: Vec<(String, String)>,
    reader: Box<dyn Read + Send>,
}

impl fmt::Debug for FetchedResponse {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("FetchedResponse")
            .field("status", &self.status)
            .field("headers_len", &self.headers.len())
            .finish_non_exhaustive()
    }
}

impl FetchedResponse {
    /// Return the final HTTP status code (`200`).
    #[inline]
    pub const fn status(&self) -> u16 {
        self.status
    }

    /// Borrow lowercased `(name, value)` response headers.
    #[inline]
    pub fn headers(&self) -> &[(String, String)] {
        &self.headers
    }

    /// Look up a response header case-insensitively.
    pub fn header(&self, name: &str) -> Option<&str> {
        header_value(&self.headers, &name.to_ascii_lowercase())
    }
}

impl Read for FetchedResponse {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        self.reader.read(buf)
    }
}

/// Build an agent whose body reads time out only when no byte arrives for
/// `transfer_timeout`. Ranges and sizes count stored bytes, so replies must not be encoded.
fn build_agent(connect_timeout: Duration, transfer_timeout: Duration) -> ureq::Agent {
    ureq::Agent::config_builder()
        .max_redirects(0)
        .http_status_as_error(false)
        .timeout_connect(Some(connect_timeout))
        .timeout_recv_response(Some(transfer_timeout))
        .timeout_per_read(Some(transfer_timeout))
        .accept_encoding("identity")
        .build()
        .into()
}

/// Open `url` for streaming reads with manual redirect tracking and cross-origin header
/// stripping.
///
/// `connect_timeout` covers opening a connection. `transfer_timeout` is the longest wait for
/// the response, and then for the next bytes of its body, so a slow body that keeps arriving
/// never times out. Connection errors and the statuses `429` and `503` are tried up to three
/// times in all. Reads from the returned body are not.
///
/// Follows up to [`MAX_HTTP_REDIRECTS`] (`5`) `301`/`302`/`303`/`307`/`308` hops, stripping
/// `headers` whenever `(scheme, host, port)` leaves the initial origin. Maps `401`/`403`/`451`
/// to [`StoreError::PolicyDenied`] and any connection error, redirect loop, or non-`200`
/// final status to [`StoreError::Unreachable`].
///
/// The body has no size limit. A caller that does not trust the server stops reading when it
/// has enough.
pub fn fetch_url(
    url: &str,
    method: HttpMethod,
    connect_timeout: Duration,
    transfer_timeout: Duration,
    headers: &[(String, String)],
) -> Result<FetchedResponse> {
    let initial = ParsedHttpUrl::parse(url).map_err(|err| StoreError::Unreachable {
        status: None,
        message: format!("{url}: {err}"),
    })?;
    let agent = build_agent(connect_timeout, transfer_timeout);
    with_retries(|| open_url(&agent, url, &initial, method, headers))
}

fn open_url(
    agent: &ureq::Agent,
    url: &str,
    initial: &ParsedHttpUrl,
    method: HttpMethod,
    headers: &[(String, String)],
) -> AttemptResult<FetchedResponse> {
    let mut chain = vec![url.to_owned()];
    let mut current = initial.clone();

    loop {
        let active_url = current.format_url();
        let same_origin = current.origin == initial.origin;
        let mut req = match method {
            HttpMethod::Get => agent.get(&active_url),
            HttpMethod::Head => agent.head(&active_url),
        };
        if same_origin {
            for (k, v) in headers {
                req = req.header(k, v);
            }
        }
        let resp = req
            .call()
            .map_err(|err| request_error(&err, &chain[chain.len() - 1]))?;
        let status = resp.status().as_u16();
        let resp_headers = lowercase_headers(&resp);

        if is_redirect_status(status) {
            let loc = header_value(&resp_headers, "location");
            let Some(location) = loc.filter(|s| !s.is_empty()) else {
                return Err(StoreError::Unreachable {
                    status: None,
                    message: format!(
                        "{}: HTTP {status} names no location (after {})",
                        chain[chain.len() - 1],
                        chain.join(" -> ")
                    ),
                }
                .into());
            };
            if chain.len() > MAX_HTTP_REDIRECTS {
                let mut full = chain.clone();
                full.push(location.to_owned());
                return Err(StoreError::Unreachable {
                    status: None,
                    message: format!(
                        "{url}: more than {MAX_HTTP_REDIRECTS} redirects ({})",
                        full.join(" -> ")
                    ),
                }
                .into());
            }
            let next =
                current
                    .resolve_redirect(location)
                    .map_err(|err| StoreError::Unreachable {
                        status: None,
                        message: format!("{}: {err}", chain[chain.len() - 1]),
                    })?;
            chain.push(next.format_url());
            current = next;
            continue;
        }

        if is_policy_denied_status(status) {
            return Err(StoreError::PolicyDenied {
                status: Some(status),
                message: format!("{}: HTTP {status} denied access", chain[chain.len() - 1]),
            }
            .into());
        }
        if status != 200 {
            let message = format!("{}: HTTP {status}", chain[chain.len() - 1]);
            return Err(status_error(status, &resp_headers, message));
        }
        let reader = Box::new(resp.into_body().into_reader());
        return Ok(FetchedResponse {
            status,
            headers: resp_headers,
            reader,
        });
    }
}

type RawHttpReply = (Vec<(String, String)>, Vec<u8>);

/// The part of a reply that a request uses.
#[derive(Copy, Clone)]
enum Want {
    Headers,
    /// A body of at most `max_len` bytes.
    Whole {
        max_len: u64,
    },
    /// `len` bytes from `offset`, asked for with a `Range` header.
    Range {
        offset: u64,
        len: usize,
    },
}

/// Read what `want` needs from a `200` or `206` body, holding no more than that in memory.
///
/// A server that ignores `Range` answers `200` with the whole object, so the bytes before
/// the range are read and dropped. One byte above a `206` range is kept, which shows the
/// caller that the reply is too long. The same holds for a whole body above its limit.
fn read_wanted(mut reader: impl Read, status: u16, want: Want) -> io::Result<Vec<u8>> {
    let mut body = Vec::new();
    match want {
        Want::Headers => {}
        Want::Whole { max_len } => {
            reader
                .take(max_len.saturating_add(1))
                .read_to_end(&mut body)?;
        }
        Want::Range { offset, len } => {
            let mut keep = len as u64;
            if status == 200 {
                io::copy(&mut reader.by_ref().take(offset), &mut io::sink())?;
            } else {
                keep = keep.saturating_add(1);
            }
            reader.take(keep).read_to_end(&mut body)?;
        }
    }
    Ok(body)
}

#[derive(Default)]
struct HttpMetadataCache {
    manifest: Option<Manifest>,
    /// Listings by the key they were read from.
    listings: HashMap<String, TierListing>,
}

/// Settings of an [`HttpTier`].
#[derive(Clone, Debug)]
#[non_exhaustive]
pub struct HttpTierOptions {
    /// Longest wait for a connection to open (`10s` by default).
    pub connect_timeout: Duration,
    /// Longest wait for a response, and then for the next bytes of its body (`10s` by
    /// default). A slow body that keeps arriving never times out.
    pub transfer_timeout: Duration,
    /// Headers sent when a call brings no [`Grant`] of its own.
    pub grant: Option<Grant>,
    /// Most redirects followed for one request (`5` by default).
    pub max_redirects: usize,
    /// Largest gap between two ranges that [`Tier::get_ranges`] still reads in one request
    /// (`4096` bytes by default).
    pub coalesce_gap: u64,
    /// Longest body that [`Tier::get`] reads, and longest part of a file that
    /// [`Tier::get_range`] reads from a server that ignores ranges (`4 GiB` by default). The
    /// body is kept in memory. [`Tier::get_at_most`] uses its own limit instead.
    pub max_body_bytes: u64,
}

impl Default for HttpTierOptions {
    fn default() -> Self {
        Self {
            connect_timeout: DEFAULT_HTTP_TIER_TIMEOUT,
            transfer_timeout: DEFAULT_HTTP_TIER_TIMEOUT,
            grant: None,
            max_redirects: MAX_HTTP_REDIRECTS,
            coalesce_gap: DEFAULT_COALESCE_GAP,
            max_body_bytes: DEFAULT_MAX_SOURCE_OBJECT_BYTES,
        }
    }
}

/// Pooled keep-alive HTTP/HTTPS [`Tier`](crate::Tier) with strict cross-origin redirect
/// credential stripping and range coalescing.
pub struct HttpTier {
    base_url: String,
    agent: ureq::Agent,
    default_grant: Option<Grant>,
    max_redirects: usize,
    coalesce_gap: u64,
    max_body_bytes: u64,
    capabilities: TierCapabilities,
    cache: Mutex<HttpMetadataCache>,
}

#[allow(dead_code)]
#[cfg(test)]
pub(crate) type HttpTierBackend = HttpTier;

impl fmt::Debug for HttpTier {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("HttpTier")
            .field("base_url", &self.base_url)
            .field("max_redirects", &self.max_redirects)
            .field("coalesce_gap", &self.coalesce_gap)
            .field("max_body_bytes", &self.max_body_bytes)
            .finish_non_exhaustive()
    }
}

impl HttpTier {
    /// Construct and validate an [`HttpTier`] for `base_url`.
    pub fn new(base_url: impl Into<String>, options: &HttpTierOptions) -> Result<Self> {
        let raw = base_url.into();
        let _ = ParsedHttpUrl::parse(&raw)?;
        Ok(Self {
            base_url: raw.trim_end_matches('/').to_owned(),
            agent: build_agent(options.connect_timeout, options.transfer_timeout),
            default_grant: options.grant.clone(),
            max_redirects: options.max_redirects,
            coalesce_gap: options.coalesce_gap,
            max_body_bytes: options.max_body_bytes,
            capabilities: TierCapabilities {
                random_read: true,
                conditional_put: false,
                cas: false,
                list_prefix: false,
                local_path: false,
                network_fs: true,
            },
            cache: Mutex::new(HttpMetadataCache::default()),
        })
    }

    /// Borrow the normalized base URL (without trailing slash).
    #[inline]
    pub fn base_url(&self) -> &str {
        &self.base_url
    }

    /// Request `key`, trying connection errors, broken bodies and the statuses `429` and
    /// `503` up to [`MAX_ATTEMPTS`] times in all.
    fn send(&self, key: &str, grant: Option<&Grant>, want: Want) -> Result<RawHttpReply> {
        validate_tier_key(key)?;
        let url_str = format!("{}/{key}", self.base_url);
        let initial = ParsedHttpUrl::parse(&url_str)?;
        let active_grant = grant.or(self.default_grant.as_ref());

        let mut headers: Vec<(String, String)> = Vec::new();
        let mut grant_names_lower: Vec<String> = Vec::new();
        if let Some(g) = active_grant {
            for (k, v) in g.headers() {
                grant_names_lower.push(k.to_ascii_lowercase());
                headers.push((k.clone(), v.clone()));
            }
        }
        if let Want::Range { offset, len } = want {
            let end = offset.saturating_add(len as u64 - 1);
            headers.retain(|(k, _)| !k.eq_ignore_ascii_case("range"));
            headers.push(("Range".to_owned(), format!("bytes={offset}-{end}")));
        }
        with_retries(|| self.send_once(key, &initial, &headers, &grant_names_lower, want))
    }

    fn send_once(
        &self,
        key: &str,
        initial: &ParsedHttpUrl,
        headers: &[(String, String)],
        grant_names_lower: &[String],
        want: Want,
    ) -> AttemptResult<RawHttpReply> {
        let mut current = initial.clone();
        for _ in 0..=self.max_redirects {
            let active_url = current.format_url();
            let outbound = filter_redirect_headers(
                headers,
                grant_names_lower,
                &initial.origin,
                &current.origin,
            );
            let mut req = match want {
                Want::Headers => self.agent.head(&active_url),
                Want::Whole { .. } | Want::Range { .. } => self.agent.get(&active_url),
            };
            for (k, v) in &outbound {
                req = req.header(k, v);
            }
            let resp = req.call().map_err(|err| {
                request_error(&err, &format!("network error reaching {active_url}"))
            })?;
            let status = resp.status().as_u16();
            let resp_headers = lowercase_headers(&resp);
            let mut reader = resp.into_body().into_reader();
            if matches!(status, 200 | 206) {
                let max_len = match want {
                    Want::Whole { max_len } => max_len,
                    _ => u64::MAX,
                };
                let announced = header_value(&resp_headers, "content-length")
                    .and_then(|v| v.trim().parse::<u64>().ok());
                if announced.is_some_and(|len| len > max_len) {
                    return Err(too_long_error(&active_url, max_len).into());
                }
                if let Want::Range { offset, len } = want
                    && status == 200
                    && offset.saturating_add(len as u64) > self.max_body_bytes
                {
                    return Err(too_long_error(&active_url, self.max_body_bytes).into());
                }
                let body = read_wanted(reader, status, want).map_err(|err| {
                    body_error(&err, &format!("body read error from {active_url}"))
                })?;
                if body.len() as u64 > max_len {
                    return Err(too_long_error(&active_url, max_len).into());
                }
                return Ok((resp_headers, body));
            }
            // The status decides the outcome, so a body that breaks here changes nothing.
            let _ = io::copy(
                &mut reader.by_ref().take(MAX_DRAINED_BYTES),
                &mut io::sink(),
            );

            if is_redirect_status(status) {
                let loc = header_value(&resp_headers, "location");
                let Some(location) = loc.filter(|s| !s.is_empty()) else {
                    return Err(StoreError::Unreachable {
                        status: None,
                        message: format!("redirect without Location for {active_url}"),
                    }
                    .into());
                };
                current =
                    current
                        .resolve_redirect(location)
                        .map_err(|_| StoreError::Unreachable {
                            status: None,
                            message: format!("invalid redirect target {location:?}"),
                        })?;
                continue;
            }
            if is_policy_denied_status(status) {
                return Err(StoreError::PolicyDenied {
                    status: Some(status),
                    message: format!("HTTP {status} denied access to {key:?}"),
                }
                .into());
            }
            if status == 404 {
                return Err(StoreError::MissingObject {
                    message: format!("object {key:?} is absent"),
                }
                .into());
            }
            let message = format!("HTTP {status} fetching {key:?}");
            return Err(status_error(status, &resp_headers, message));
        }

        Err(StoreError::Unreachable {
            status: None,
            message: format!("too many redirects fetching {key:?}"),
        }
        .into())
    }

    /// Fetch and cache the remote `strongroom.cbor` [`Manifest`].
    pub fn read_manifest(&self, grant: Option<&Grant>) -> Result<Manifest> {
        if let Some(m) = self.cache.lock().expect("http cache mutex").manifest {
            return Ok(m);
        }
        let raw = self.get_at_most(MANIFEST_NAME, MAX_MANIFEST_BYTES, grant)?;
        let manifest = Manifest::decode(&raw)?;
        self.cache.lock().expect("http cache mutex").manifest = Some(manifest);
        Ok(manifest)
    }

    /// Fetch the remote [`TierListing`] at `key` and keep it for the life of this tier.
    pub fn read_listing(&self, key: &str, grant: Option<&Grant>) -> Result<TierListing> {
        if let Some(l) = self
            .cache
            .lock()
            .expect("http cache mutex")
            .listings
            .get(key)
        {
            return Ok(l.clone());
        }
        let raw = self.get(key, grant)?;
        let listing = TierListing::decode(&raw)?;
        self.cache
            .lock()
            .expect("http cache mutex")
            .listings
            .insert(key.to_owned(), listing.clone());
        Ok(listing)
    }
}

impl Tier for HttpTier {
    #[inline]
    fn capabilities(&self) -> TierCapabilities {
        self.capabilities
    }

    fn get(&self, key: &str, grant: Option<&Grant>) -> Result<Vec<u8>> {
        self.get_at_most(key, self.max_body_bytes, grant)
    }

    fn get_at_most(&self, key: &str, max_len: u64, grant: Option<&Grant>) -> Result<Vec<u8>> {
        let (_, body) = self.send(key, grant, Want::Whole { max_len })?;
        Ok(body)
    }

    fn get_range(
        &self,
        key: &str,
        offset: u64,
        length: u64,
        grant: Option<&Grant>,
    ) -> Result<Vec<u8>> {
        if length == 0 {
            validate_tier_key(key)?;
            return Ok(Vec::new());
        }
        let len_usize = checked_range_len(offset, length)?;
        let want = Want::Range {
            offset,
            len: len_usize,
        };
        let (_, body) = self.send(key, grant, want)?;
        if body.len() != len_usize {
            return Err(StoreError::Integrity {
                message: format!(
                    "range response for {key:?} at {offset} has the wrong length: {}{} != \
                     {len_usize}",
                    if body.len() > len_usize {
                        "at least "
                    } else {
                        ""
                    },
                    body.len()
                ),
            });
        }
        Ok(body)
    }

    fn get_ranges(
        &self,
        key: &str,
        ranges: &[(u64, u64)],
        grant: Option<&Grant>,
    ) -> Result<Vec<Vec<u8>>> {
        if ranges.is_empty() {
            return Ok(Vec::new());
        }
        let merged = coalesce_ranges(ranges, self.coalesce_gap);
        let mut fetched = Vec::with_capacity(merged.len());
        for &(off, len) in &merged {
            fetched.push((off, self.get_range(key, off, len, grant)?));
        }
        let mut results = Vec::with_capacity(ranges.len());
        for &(off, len) in ranges {
            if len == 0 {
                results.push(Vec::new());
                continue;
            }
            let mut slice_out = None;
            for &(m_off, ref m_data) in &fetched {
                let m_end = m_off + (m_data.len() as u64);
                if m_off <= off && off.saturating_add(len) <= m_end {
                    let rel = (off - m_off) as usize;
                    let len_usize = (len as usize).min(m_data.len() - rel);
                    slice_out = Some(m_data[rel..rel + len_usize].to_vec());
                    break;
                }
            }
            results.push(slice_out.unwrap_or_default());
        }
        Ok(results)
    }

    fn head(&self, key: &str, grant: Option<&Grant>) -> Result<ObjectMeta> {
        let (headers, _) = self.send(key, grant, Want::Headers)?;
        let raw_len = header_value(&headers, "content-length");
        let Some(size) = raw_len.and_then(|s| s.parse::<u64>().ok()) else {
            return Err(StoreError::Unreachable {
                status: None,
                message: format!("HEAD response for {key:?} missing Content-Length"),
            });
        };
        Ok(ObjectMeta::new(key, size))
    }

    fn list(&self, _prefix: &str, _grant: Option<&Grant>) -> Result<Vec<ObjectMeta>> {
        Err(StoreError::PolicyDenied {
            status: None,
            message: "HTTP tier backend does not support prefix listing".to_owned(),
        })
    }

    fn put(
        &self,
        _key: &str,
        _data: &[u8],
        _if_none_match: bool,
        _grant: Option<&Grant>,
    ) -> Result<bool> {
        Err(StoreError::PolicyDenied {
            status: None,
            message: "HTTP tier backend is read-only".to_owned(),
        })
    }

    fn cas(
        &self,
        _key: &str,
        _expected: Option<&[u8]>,
        _new_data: &[u8],
        _grant: Option<&Grant>,
    ) -> Result<bool> {
        Err(StoreError::PolicyDenied {
            status: None,
            message: "HTTP tier backend is read-only".to_owned(),
        })
    }

    fn remove(&self, _key: &str, _grant: Option<&Grant>) -> Result<()> {
        Err(StoreError::PolicyDenied {
            status: None,
            message: "HTTP tier backend is read-only".to_owned(),
        })
    }
}
