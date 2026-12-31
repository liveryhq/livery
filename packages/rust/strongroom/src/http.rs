//! Synchronous `ureq` + `rustls` HTTP/HTTPS tier backend, remote sources, and redirect-safe
//! URL fetching (`#[cfg(feature = "http")]`).

use std::fmt;
use std::io::Read;
use std::sync::Mutex;
use std::time::Duration;

use crate::digest::Algorithm;
use crate::error::{Result, StoreError};
use crate::manifest::{MANIFEST_NAME, Manifest};
use crate::records::TierListing;
use crate::tier::{
    DEFAULT_COALESCE_GAP, Grant, ObjectMeta, ParsedHttpUrl, Tier, TierCapabilities,
    checked_range_len, coalesce_ranges, filter_redirect_headers, validate_tier_key,
};

/// Maximum number of HTTP redirects followed before refusing the chain (`5`).
pub const MAX_HTTP_REDIRECTS: usize = 5;
/// Default HTTP tier request timeout (`10` seconds) for [`HttpTier`].
pub const DEFAULT_HTTP_TIER_TIMEOUT: Duration = Duration::from_secs(10);

fn is_redirect_status(status: u16) -> bool {
    matches!(status, 301 | 302 | 303 | 307 | 308)
}

fn is_policy_denied_status(status: u16) -> bool {
    matches!(status, 401 | 403 | 451)
}

/// HTTP request verb accepted by [`fetch_url`].
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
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
        let lower = name.to_ascii_lowercase();
        self.headers
            .iter()
            .find(|(k, _)| k == &lower)
            .map(|(_, v)| v.as_str())
    }
}

impl Read for FetchedResponse {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        self.reader.read(buf)
    }
}

fn build_agent(connect_timeout: Duration, transfer_timeout: Duration) -> ureq::Agent {
    ureq::Agent::config_builder()
        .max_redirects(0)
        .http_status_as_error(false)
        .timeout_connect(Some(connect_timeout))
        .timeout_recv_response(Some(transfer_timeout))
        .timeout_recv_body(Some(transfer_timeout))
        .build()
        .into()
}

/// Open `url` for streaming reads with manual redirect tracking and cross-origin header
/// stripping.
///
/// Follows up to [`MAX_HTTP_REDIRECTS`] (`5`) `301`/`302`/`303`/`307`/`308` hops, stripping
/// `headers` whenever `(scheme, host, port)` leaves the initial origin. Maps `401`/`403`/`451`
/// to [`StoreError::PolicyDenied`] and any connection error, redirect loop, or non-`200`
/// final status to [`StoreError::Unreachable`].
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
        let resp = req.call().map_err(|err| StoreError::Unreachable {
            status: None,
            message: format!("{}: {err}", chain[chain.len() - 1]),
        })?;
        let status = resp.status().as_u16();
        let resp_headers: Vec<(String, String)> = resp
            .headers()
            .iter()
            .filter_map(|(k, v)| {
                v.to_str()
                    .ok()
                    .map(|val| (k.as_str().to_ascii_lowercase(), val.to_owned()))
            })
            .collect();

        if is_redirect_status(status) {
            let loc = resp_headers
                .iter()
                .find(|(k, _)| k == "location")
                .map(|(_, v)| v.as_str());
            let Some(location) = loc.filter(|s| !s.is_empty()) else {
                return Err(StoreError::Unreachable {
                    status: None,
                    message: format!(
                        "{}: HTTP {status} names no location (after {})",
                        chain[chain.len() - 1],
                        chain.join(" -> ")
                    ),
                });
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
                });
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
            });
        }
        if status != 200 {
            return Err(StoreError::Unreachable {
                status: Some(status),
                message: format!("{}: HTTP {status}", chain[chain.len() - 1]),
            });
        }
        let reader = Box::new(resp.into_body().into_reader());
        return Ok(FetchedResponse {
            status,
            headers: resp_headers,
            reader,
        });
    }
}

type RawHttpReply = (u16, Vec<(String, String)>, Vec<u8>);

#[derive(Default)]
struct HttpMetadataCache {
    manifest: Option<Manifest>,
    listing: Option<TierListing>,
}

/// Pooled keep-alive HTTP/HTTPS [`Tier`](crate::Tier) with strict cross-origin redirect
/// credential stripping and range coalescing.
pub struct HttpTier {
    base_url: String,
    agent: ureq::Agent,
    default_grant: Option<Grant>,
    max_redirects: usize,
    coalesce_gap: u64,
    algorithm: Algorithm,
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
            .field("algorithm", &self.algorithm)
            .finish_non_exhaustive()
    }
}

impl HttpTier {
    /// Construct and validate an [`HttpTier`] for `base_url`.
    pub fn new(
        base_url: impl Into<String>,
        timeout: Duration,
        default_grant: Option<Grant>,
        max_redirects: usize,
        coalesce_gap: u64,
        algorithm: Algorithm,
    ) -> Result<Self> {
        algorithm.ensure_enabled()?;
        let raw = base_url.into();
        let _ = ParsedHttpUrl::parse(&raw)?;
        let trimmed = raw.trim_end_matches('/').to_owned();
        let agent = build_agent(timeout, timeout);
        Ok(Self {
            base_url: trimmed,
            agent,
            default_grant,
            max_redirects,
            coalesce_gap,
            algorithm,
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

    /// Construct an [`HttpTier`] with standard defaults (`10s` timeout, `5`
    /// redirects, `4096`-byte range coalescing).
    pub fn with_defaults(base_url: impl Into<String>, algorithm: Algorithm) -> Result<Self> {
        Self::new(
            base_url,
            DEFAULT_HTTP_TIER_TIMEOUT,
            None,
            MAX_HTTP_REDIRECTS,
            DEFAULT_COALESCE_GAP,
            algorithm,
        )
    }

    /// Borrow the normalized base URL (without trailing slash).
    #[inline]
    pub fn base_url(&self) -> &str {
        &self.base_url
    }

    fn send(
        &self,
        method: HttpMethod,
        key: &str,
        grant: Option<&Grant>,
        extra_headers: &[(&str, String)],
    ) -> Result<RawHttpReply> {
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
        for (ek, ev) in extra_headers {
            headers.retain(|(k, _)| !k.eq_ignore_ascii_case(ek));
            headers.push(((*ek).to_owned(), ev.clone()));
        }

        let mut current = initial.clone();
        for _ in 0..=self.max_redirects {
            let active_url = current.format_url();
            let outbound = filter_redirect_headers(
                &headers,
                &grant_names_lower,
                &initial.origin,
                &current.origin,
            );
            let mut req = match method {
                HttpMethod::Get => self.agent.get(&active_url),
                HttpMethod::Head => self.agent.head(&active_url),
            };
            for (k, v) in &outbound {
                req = req.header(k, v);
            }
            let resp = req.call().map_err(|err| StoreError::Unreachable {
                status: None,
                message: format!("network error reaching {active_url}: {err}"),
            })?;
            let status = resp.status().as_u16();
            let resp_headers: Vec<(String, String)> = resp
                .headers()
                .iter()
                .filter_map(|(k, v)| {
                    v.to_str()
                        .ok()
                        .map(|val| (k.as_str().to_ascii_lowercase(), val.to_owned()))
                })
                .collect();
            let mut body = Vec::new();
            if method == HttpMethod::Get {
                resp.into_body()
                    .into_reader()
                    .read_to_end(&mut body)
                    .map_err(|err| StoreError::Unreachable {
                        status: None,
                        message: format!("body read error from {active_url}: {err}"),
                    })?;
            }

            if is_redirect_status(status) {
                let loc = resp_headers
                    .iter()
                    .find(|(k, _)| k == "location")
                    .map(|(_, v)| v.as_str());
                let Some(location) = loc.filter(|s| !s.is_empty()) else {
                    return Err(StoreError::Unreachable {
                        status: None,
                        message: format!("redirect without Location for {active_url}"),
                    });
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
                });
            }
            if status == 404 {
                return Err(StoreError::MissingObject {
                    message: format!("object {key:?} is absent"),
                });
            }
            if status != 200 && status != 206 {
                return Err(StoreError::Unreachable {
                    status: Some(status),
                    message: format!("HTTP {status} fetching {key:?}"),
                });
            }
            return Ok((status, resp_headers, body));
        }

        Err(StoreError::Unreachable {
            status: None,
            message: format!("too many redirects fetching {key:?}"),
        })
    }

    /// Fetch and cache the remote `strongroom.cbor` [`Manifest`].
    pub fn read_manifest(&self, grant: Option<&Grant>) -> Result<Manifest> {
        if let Some(m) = self.cache.lock().expect("http cache mutex").manifest {
            return Ok(m);
        }
        let raw = self.get(MANIFEST_NAME, grant)?;
        let manifest = Manifest::decode(&raw)?;
        self.cache.lock().expect("http cache mutex").manifest = Some(manifest);
        Ok(manifest)
    }

    /// Fetch and cache the remote `listing.cbor` [`TierListing`].
    pub fn read_listing(&self, key: &str, grant: Option<&Grant>) -> Result<TierListing> {
        if let Some(ref l) = self.cache.lock().expect("http cache mutex").listing {
            return Ok(l.clone());
        }
        let raw = self.get(key, grant)?;
        let listing = TierListing::decode(&raw)?;
        self.cache.lock().expect("http cache mutex").listing = Some(listing.clone());
        Ok(listing)
    }
}

impl Tier for HttpTier {
    #[inline]
    fn capabilities(&self) -> TierCapabilities {
        self.capabilities
    }

    fn get(&self, key: &str, grant: Option<&Grant>) -> Result<Vec<u8>> {
        let (_, _, body) = self.send(HttpMethod::Get, key, grant, &[])?;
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
        let end = offset + (length - 1);
        let (status, _, mut body) = self.send(
            HttpMethod::Get,
            key,
            grant,
            &[("Range", format!("bytes={offset}-{end}"))],
        )?;
        if status == 200 {
            let start = usize::try_from(offset).unwrap_or(usize::MAX);
            body = if start >= body.len() {
                Vec::new()
            } else {
                let stop = body.len().min(start.saturating_add(len_usize));
                body[start..stop].to_vec()
            };
        }
        if body.len() != len_usize {
            return Err(StoreError::Integrity {
                message: format!(
                    "short range response for {key:?} at {offset}: {} != {len_usize}",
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
        let (_, headers, _) = self.send(HttpMethod::Head, key, grant, &[])?;
        let raw_len = headers
            .iter()
            .find(|(k, _)| k == "content-length")
            .map(|(_, v)| v.as_str());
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
