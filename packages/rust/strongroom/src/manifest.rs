//! Root store manifest (`strongroom.cbor`, `layout = 1`, `spec/layout.md`).

use livery_cbor::{ItemKind, Writer, is_canonical_key_order};

use crate::cbor_util::validate_cbor;
use crate::digest::{Algorithm, STORE_ID_SIZE};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::Profile;

/// Filename of the store root manifest.
pub const MANIFEST_NAME: &str = "strongroom.cbor";
/// Supported on-disk Strongroom layout version (`1`).
pub const LAYOUT_VERSION: u64 = 1;

const _: () = assert!(is_canonical_key_order(&[
    "layout",
    "profile",
    "store_id",
    "algorithm",
]));

/// Store root manifest persisted at `strongroom.cbor`.
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
pub struct Manifest {
    algorithm: Algorithm,
    layout: u64,
    store_id: [u8; STORE_ID_SIZE],
    profile: Option<Profile>,
}

impl Manifest {
    /// Construct a validated [`Manifest`] for `layout = 1`.
    pub fn new(
        algorithm: Algorithm,
        layout: u64,
        store_id: [u8; STORE_ID_SIZE],
        profile: Option<Profile>,
    ) -> Result<Self> {
        if layout != LAYOUT_VERSION {
            return Err(StoreError::format(
                FormatErrorKind::UnsupportedLayout,
                format!("manifest.layout {layout} is unsupported (expected {LAYOUT_VERSION})"),
            ));
        }
        Ok(Self {
            algorithm,
            layout,
            store_id,
            profile,
        })
    }

    /// Return the store's object digest [`Algorithm`].
    #[inline]
    pub const fn algorithm(&self) -> Algorithm {
        self.algorithm
    }

    /// Return the store's on-disk layout version (`1`).
    #[inline]
    pub const fn layout(&self) -> u64 {
        self.layout
    }

    /// Borrow the 16-byte random store identity.
    #[inline]
    pub const fn store_id(&self) -> &[u8; STORE_ID_SIZE] {
        &self.store_id
    }

    /// Return the explicit profile field (`None` when omitted in `strongroom.cbor`).
    #[inline]
    pub const fn profile(&self) -> Option<Profile> {
        self.profile
    }

    /// Return the active filesystem profile, defaulting to [`Profile::Portable`].
    #[inline]
    pub fn effective_profile(&self) -> Profile {
        self.profile.unwrap_or(Profile::Portable)
    }

    /// Encode this manifest as deterministic CBOR bytes.
    pub fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(96);
        let count = if self.profile.is_some() { 4 } else { 3 };
        let mut writer = Writer::new(&mut out);
        writer
            .write_map(count, |map| {
                map.write_u64("layout", self.layout)?;
                if let Some(profile) = self.profile {
                    map.write_str("profile", profile.as_str())?;
                }
                map.write_bytes("store_id", &self.store_id)?;
                map.write_str("algorithm", self.algorithm.as_str())
            })
            .expect("manifest map");
        writer.finish().expect("manifest writer finish");
        out
    }

    /// Decode and validate a `strongroom.cbor` manifest.
    pub fn decode(data: &[u8]) -> Result<Self> {
        let mut reader = validate_cbor(data, "manifest")?;
        if reader.peek_kind().ok() != Some(ItemKind::Map) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "manifest must be a CBOR map",
            ));
        }
        let mut map = reader.read_map().expect("validated manifest map");
        let mut algorithm: Option<Algorithm> = None;
        let mut layout: Option<u64> = None;
        let mut store_id: Option<[u8; STORE_ID_SIZE]> = None;
        let mut profile: Option<Profile> = None;

        while let Some((key, val)) = map.next_entry().expect("validated manifest entry") {
            match key {
                "layout" => {
                    if val.peek_kind().ok() != Some(ItemKind::Int) {
                        return Err(StoreError::format(
                            FormatErrorKind::UnsupportedLayout,
                            "manifest.layout must be an integer",
                        ));
                    }
                    let v = val.read_u64().map_err(|_| {
                        StoreError::format(
                            FormatErrorKind::UnsupportedLayout,
                            "manifest.layout is out of u64 range",
                        )
                    })?;
                    layout = Some(v);
                }
                "profile" => {
                    if val.peek_kind().ok() != Some(ItemKind::Text) {
                        return Err(StoreError::format(
                            FormatErrorKind::UnknownProfile,
                            "manifest.profile must be a string",
                        ));
                    }
                    let s = val.read_str().expect("validated manifest.profile");
                    profile = Some(Profile::parse(s)?);
                }
                "store_id" => {
                    if val.peek_kind().ok() != Some(ItemKind::Bytes) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidDigest,
                            "manifest.store_id must be a 16-byte string",
                        ));
                    }
                    let b = val.read_bytes().expect("validated manifest.store_id");
                    let arr = <[u8; STORE_ID_SIZE]>::try_from(b).map_err(|_| {
                        StoreError::format(
                            FormatErrorKind::InvalidDigest,
                            format!("manifest.store_id must be exactly {STORE_ID_SIZE} bytes"),
                        )
                    })?;
                    store_id = Some(arr);
                }
                "algorithm" => {
                    if val.peek_kind().ok() != Some(ItemKind::Text) {
                        return Err(StoreError::format(
                            FormatErrorKind::UnknownAlgorithm,
                            "manifest.algorithm must be a string",
                        ));
                    }
                    let s = val.read_str().expect("validated manifest.algorithm");
                    algorithm = Some(Algorithm::parse_known(s)?);
                }
                other => {
                    return Err(StoreError::format(
                        FormatErrorKind::InvalidKey,
                        format!("manifest has unexpected key {other:?}"),
                    ));
                }
            }
        }
        map.finish().expect("validated manifest map finish");
        reader.finish().expect("validated manifest reader finish");

        let (Some(alg), Some(lay), Some(sid)) = (algorithm, layout, store_id) else {
            return Err(StoreError::format(
                FormatErrorKind::InvalidKey,
                "manifest is missing required keys (algorithm, layout, store_id)",
            ));
        };
        Self::new(alg, lay, sid, profile)
    }
}
