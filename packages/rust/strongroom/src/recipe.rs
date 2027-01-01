//! Unified large-blob Recipe codec (`SRR1`, `spec/recipe.md`).

#[cfg(all(test, feature = "fs"))]
use std::fmt;

#[cfg(feature = "fs")]
use livery_cbor::Writer;
use livery_cbor::{ItemKind, Reader};

use crate::cbor_util::{read_digest32, read_pos_uint, read_uint, validate_cbor};
use crate::digest::DIGEST_SIZE;
use crate::error::{FormatErrorKind, Result, StoreError};

/// 4-byte CBOR magic tag identifying a recipe (`b"SRR1"`).
pub(crate) const MAGIC_RECIPE: &[u8; 4] = b"SRR1";

/// Discriminant tag for an `SRR1` recipe segment (`0..=4`).
#[cfg(all(test, feature = "fs"))]
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
#[repr(u8)]
pub(crate) enum SegmentKind {
    /// Whole chunk blob (`[0, digest, size]`).
    Chunk = 0,
    /// Byte sub-slice of a blob (`[1, digest, offset, size]`).
    Slice = 1,
    /// Inline non-empty byte literal (`[2, data]`).
    Literal = 2,
    /// Zero-filled sparse hole (`[3, size]`).
    Hole = 3,
    /// Nested sub-recipe span (`[4, digest, span_size]`).
    Span = 4,
}

#[cfg(all(test, feature = "fs"))]
impl SegmentKind {
    /// Return the numeric wire discriminant (`0..=4`).
    #[inline]
    pub(crate) const fn to_u8(self) -> u8 {
        self as u8
    }

    /// Return the lowercase diagnostic name.
    #[inline]
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Chunk => "chunk",
            Self::Slice => "slice",
            Self::Literal => "literal",
            Self::Hole => "hole",
            Self::Span => "span",
        }
    }
}

#[cfg(all(test, feature = "fs"))]
impl fmt::Display for SegmentKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// One validated segment inside an `SRR1` [`Recipe`].
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub(crate) enum RecipeSegment {
    /// Whole chunk object of `size >= 1` bytes.
    Chunk {
        /// 32-byte chunk digest.
        digest: [u8; DIGEST_SIZE],
        /// Exact chunk byte size (`>= 1`).
        size: u64,
    },
    /// Sub-range `[offset .. offset + size]` of an object.
    Slice {
        /// 32-byte target object digest.
        digest: [u8; DIGEST_SIZE],
        /// Starting byte offset (`>= 0`).
        offset: u64,
        /// Slice byte length (`>= 1`).
        size: u64,
    },
    /// Non-empty inline literal bytes.
    Literal {
        /// Non-empty literal payload.
        data: Vec<u8>,
    },
    /// Sparse zero-byte hole of `size >= 1` bytes.
    Hole {
        /// Zero-filled byte length (`>= 1`).
        size: u64,
    },
    /// Nested `SRR1` sub-recipe producing `span_size >= 1` bytes.
    Span {
        /// 32-byte sub-recipe digest.
        digest: [u8; DIGEST_SIZE],
        /// Total logical byte length produced by the sub-recipe (`>= 1`).
        span_size: u64,
    },
}

impl RecipeSegment {
    /// Construct and validate a [`RecipeSegment::Chunk`].
    pub(crate) fn chunk(digest: [u8; DIGEST_SIZE], size: u64) -> Result<Self> {
        if size == 0 {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "chunk.size must be >= 1",
            ));
        }
        Ok(Self::Chunk { digest, size })
    }

    /// Construct and validate a [`RecipeSegment::Slice`].
    pub(crate) fn slice(digest: [u8; DIGEST_SIZE], offset: u64, size: u64) -> Result<Self> {
        if size == 0 {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "slice.size must be >= 1",
            ));
        }
        Ok(Self::Slice {
            digest,
            offset,
            size,
        })
    }

    /// Construct and validate a [`RecipeSegment::Literal`].
    pub(crate) fn literal(data: Vec<u8>) -> Result<Self> {
        if data.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::EmptyCollection,
                "literal.data must be non-empty bytes",
            ));
        }
        Ok(Self::Literal { data })
    }

    /// Construct and validate a [`RecipeSegment::Hole`].
    pub(crate) fn hole(size: u64) -> Result<Self> {
        if size == 0 {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "hole.size must be >= 1",
            ));
        }
        Ok(Self::Hole { size })
    }

    /// Construct and validate a [`RecipeSegment::Span`].
    pub(crate) fn span(digest: [u8; DIGEST_SIZE], span_size: u64) -> Result<Self> {
        if span_size == 0 {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "span.span_size must be >= 1",
            ));
        }
        Ok(Self::Span { digest, span_size })
    }

    /// Return the segment's [`SegmentKind`].
    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) const fn kind(&self) -> SegmentKind {
        match self {
            Self::Chunk { .. } => SegmentKind::Chunk,
            Self::Slice { .. } => SegmentKind::Slice,
            Self::Literal { .. } => SegmentKind::Literal,
            Self::Hole { .. } => SegmentKind::Hole,
            Self::Span { .. } => SegmentKind::Span,
        }
    }

    /// Return the logical byte length contributed by this segment (`>= 1`).
    #[inline]
    pub(crate) fn span_len(&self) -> u64 {
        match self {
            Self::Chunk { size, .. } | Self::Slice { size, .. } | Self::Hole { size } => *size,
            Self::Literal { data } => data.len() as u64,
            Self::Span { span_size, .. } => *span_size,
        }
    }

    /// Return the referenced 32-byte object digest, if this segment references one.
    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) const fn referenced_digest(&self) -> Option<&[u8; DIGEST_SIZE]> {
        match self {
            Self::Chunk { digest, .. } | Self::Slice { digest, .. } | Self::Span { digest, .. } => {
                Some(digest)
            }
            Self::Literal { .. } | Self::Hole { .. } => None,
        }
    }

    #[cfg(any(feature = "fs", all(test, feature = "fs")))]
    pub(crate) fn write_cbor(
        &self,
        writer: &mut Writer<'_>,
    ) -> std::result::Result<(), livery_cbor::CodecError> {
        match self {
            Self::Chunk { digest, size } => writer.write_array(3, |arr| {
                arr.write_u64(0)?;
                arr.write_bytes(digest)?;
                arr.write_u64(*size)
            }),
            Self::Slice {
                digest,
                offset,
                size,
            } => writer.write_array(4, |arr| {
                arr.write_u64(1)?;
                arr.write_bytes(digest)?;
                arr.write_u64(*offset)?;
                arr.write_u64(*size)
            }),
            Self::Literal { data } => writer.write_array(2, |arr| {
                arr.write_u64(2)?;
                arr.write_bytes(data)
            }),
            Self::Hole { size } => writer.write_array(2, |arr| {
                arr.write_u64(3)?;
                arr.write_u64(*size)
            }),
            Self::Span { digest, span_size } => writer.write_array(3, |arr| {
                arr.write_u64(4)?;
                arr.write_bytes(digest)?;
                arr.write_u64(*span_size)
            }),
        }
    }

    fn read_cbor(reader: &mut Reader<'_>) -> Result<Self> {
        if reader.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "recipe segment must be an array of at least 2 elements",
            ));
        }
        let mut arr = reader.read_array().expect("validated recipe segment array");
        let arity = arr.len();
        if arity < 2 {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "recipe segment must be an array of at least 2 elements",
            ));
        }
        let tag_elem = arr.item().expect("validated recipe segment tag");
        if tag_elem.peek_kind().ok() != Some(ItemKind::Int) {
            return Err(StoreError::format(
                FormatErrorKind::UnknownKind,
                "recipe segment tag must be an integer",
            ));
        }
        let tag = tag_elem.read_u64().map_err(|_| {
            StoreError::format(
                FormatErrorKind::UnknownKind,
                "recipe segment tag out of range",
            )
        })?;
        let seg = match (tag, arity) {
            (0, 3) => {
                let digest = read_digest_in_seg(arr.item().expect("chunk.digest"), "chunk.digest")?;
                let size = read_pos_uint(arr.item().expect("chunk.size"), "chunk.size")?;
                Self::chunk(digest, size)?
            }
            (1, 4) => {
                let digest = read_digest_in_seg(arr.item().expect("slice.digest"), "slice.digest")?;
                let offset = read_uint(arr.item().expect("slice.offset"), "slice.offset")?;
                let size = read_pos_uint(arr.item().expect("slice.size"), "slice.size")?;
                Self::slice(digest, offset, size)?
            }
            (2, 2) => {
                let d_elem = arr.item().expect("literal.data");
                if d_elem.peek_kind().ok() != Some(ItemKind::Bytes) {
                    return Err(StoreError::format(
                        FormatErrorKind::InvalidFormat,
                        "literal segment must be [2, bytes]",
                    ));
                }
                let data = d_elem
                    .read_bytes()
                    .expect("validated literal bytes")
                    .to_vec();
                Self::literal(data)?
            }
            (3, 2) => {
                let size = read_pos_uint(arr.item().expect("hole.size"), "hole.size")?;
                Self::hole(size)?
            }
            (4, 3) => {
                let digest = read_digest_in_seg(arr.item().expect("span.digest"), "span.digest")?;
                let span_size =
                    read_pos_uint(arr.item().expect("span.span_size"), "span.span_size")?;
                Self::span(digest, span_size)?
            }
            _ => {
                return Err(StoreError::format(
                    FormatErrorKind::UnknownKind,
                    format!("invalid recipe segment tag {tag} or arity {arity}"),
                ));
            }
        };
        arr.finish().expect("validated recipe segment finish");
        Ok(seg)
    }
}

fn read_digest_in_seg(reader: &mut Reader<'_>, where_ctx: &str) -> Result<[u8; DIGEST_SIZE]> {
    if reader.peek_kind().ok() != Some(ItemKind::Bytes) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("{where_ctx} must be bytes"),
        ));
    }
    read_digest32(reader, where_ctx)
}

/// Validated `SRR1` recipe assembling a large logical blob from chunks, slices, literals,
/// holes, and sub-recipe spans.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub(crate) struct Recipe {
    total_size: u64,
    segments: Vec<RecipeSegment>,
    chunker: Option<String>,
}

impl Recipe {
    /// Construct and validate a [`Recipe`].
    pub(crate) fn new(
        total_size: u64,
        segments: Vec<RecipeSegment>,
        chunker: Option<String>,
    ) -> Result<Self> {
        if matches!(chunker.as_deref(), Some("")) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "recipe.chunker must be None or a non-empty string",
            ));
        }
        if segments.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::EmptyRecipe,
                "recipe must contain at least one segment",
            ));
        }
        let mut computed = 0u64;
        for seg in &segments {
            computed = computed.checked_add(seg.span_len()).ok_or_else(|| {
                StoreError::format(
                    FormatErrorKind::SizeMismatch,
                    "recipe segment lengths overflowed u64",
                )
            })?;
        }
        if computed != total_size {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                format!("recipe.total_size {total_size} != segment sum {computed}"),
            ));
        }
        Ok(Self {
            total_size,
            segments,
            chunker,
        })
    }

    /// Return the total logical byte size reconstructed by this recipe.
    #[inline]
    pub(crate) const fn total_size(&self) -> u64 {
        self.total_size
    }

    /// Borrow the ordered [`RecipeSegment`] list.
    #[inline]
    pub(crate) fn segments(&self) -> &[RecipeSegment] {
        &self.segments
    }

    /// Return the optional chunker label (for example `"fastcdc-v1"`).
    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) fn chunker(&self) -> Option<&str> {
        self.chunker.as_deref()
    }

    /// Encode this recipe as deterministic `SRR1` CBOR bytes.
    #[cfg(feature = "fs")]
    pub(crate) fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(32 + self.segments.len() * 44);
        let mut writer = Writer::new(&mut out);
        writer
            .write_array(4, |arr| {
                arr.write_bytes(MAGIC_RECIPE)?;
                arr.write_u64(self.total_size)?;
                match &self.chunker {
                    Some(c) => arr.write_str(c)?,
                    None => arr.write_null()?,
                }
                arr.write_array(self.segments.len() as u64, |s_arr| {
                    for seg in &self.segments {
                        s_arr.write_item(|sw| seg.write_cbor(sw))?;
                    }
                    Ok(())
                })
            })
            .expect("recipe array");
        writer.finish().expect("recipe writer finish");
        out
    }

    /// Decode and validate an `SRR1` recipe.
    pub(crate) fn decode(data: &[u8]) -> Result<Self> {
        let mut reader = validate_cbor(data, "recipe")?;
        if reader.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "recipe must be a 4-element CBOR array",
            ));
        }
        let mut arr = reader.read_array().expect("validated recipe array");
        if arr.len() != 4 {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "recipe must be a 4-element CBOR array",
            ));
        }
        let magic_elem = arr.item().expect("validated recipe magic");
        if magic_elem.peek_kind().ok() != Some(ItemKind::Bytes)
            || magic_elem.read_bytes().expect("validated recipe magic") != MAGIC_RECIPE
        {
            return Err(StoreError::format(
                FormatErrorKind::BadMagic,
                "recipe magic tag must be b\"SRR1\"",
            ));
        }
        let total_size = read_uint(arr.item().expect("recipe.total_size"), "recipe.total_size")?;
        let chunker_elem = arr.item().expect("recipe.chunker");
        let chunker = match chunker_elem.peek_kind().ok() {
            Some(ItemKind::Null) => {
                chunker_elem.read_null().expect("validated recipe.chunker");
                None
            }
            Some(ItemKind::Text) => {
                let s = chunker_elem.read_str().expect("validated recipe.chunker");
                if s.is_empty() {
                    return Err(StoreError::format(
                        FormatErrorKind::InvalidFormat,
                        "recipe.chunker must be null or a non-empty string",
                    ));
                }
                Some(s.to_owned())
            }
            _ => {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidFormat,
                    "recipe.chunker must be null or a non-empty string",
                ));
            }
        };
        let segs_elem = arr.item().expect("recipe.segments");
        if segs_elem.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "recipe.segments must be an array",
            ));
        }
        let mut s_arr = segs_elem.read_array().expect("validated recipe.segments");
        let mut segments = Vec::with_capacity(s_arr.bounded_capacity());
        while let Some(item) = s_arr.next_item().expect("validated recipe segment") {
            segments.push(RecipeSegment::read_cbor(item)?);
        }
        s_arr.finish().expect("validated recipe.segments finish");
        arr.finish().expect("validated recipe array finish");
        reader.finish().expect("validated recipe reader finish");

        Self::new(total_size, segments, chunker)
    }
}

/// Fewest segments in a group that content ends (`spec/recipe.md`, Nesting).
#[cfg(feature = "fs")]
const MIN_GROUP_SEGMENTS: usize = 64;

/// Most segments in a group (`spec/recipe.md`, Nesting).
#[cfg(feature = "fs")]
const MAX_GROUP_SEGMENTS: usize = 1024;

/// Builds the nested recipes of a chunked file from its chunks in order.
///
/// It keeps one unfinished group per level, so its memory does not grow with the file.
/// The chunks alone decide the groups, and so the root digest.
#[cfg(feature = "fs")]
pub(crate) struct RecipeBuilder {
    chunker: &'static str,
    levels: Vec<Vec<RecipeSegment>>,
    total_size: u64,
}

#[cfg(feature = "fs")]
impl RecipeBuilder {
    /// Start a file that `chunker` cuts.
    pub(crate) const fn new(chunker: &'static str) -> Self {
        Self {
            chunker,
            levels: Vec::new(),
            total_size: 0,
        }
    }

    /// Add the next chunk, and give every recipe that it completes to `store`, which
    /// returns the digest of the recipe.
    pub(crate) fn push(
        &mut self,
        digest: [u8; DIGEST_SIZE],
        size: u64,
        store: &mut dyn FnMut(&Recipe) -> Result<[u8; DIGEST_SIZE]>,
    ) -> Result<()> {
        let mut segment = RecipeSegment::chunk(digest, size)?;
        let mut last_byte = digest[DIGEST_SIZE - 1];
        self.total_size = self.total_size.saturating_add(size);
        for level in 0.. {
            if level == self.levels.len() {
                self.levels.push(Vec::new());
            }
            let group = &mut self.levels[level];
            group.push(segment);
            let ends = group.len() == MAX_GROUP_SEGMENTS
                || (group.len() >= MIN_GROUP_SEGMENTS && last_byte == 0);
            if !ends {
                break;
            }
            let (digest, parent) = self.close(level, store)?;
            last_byte = digest[DIGEST_SIZE - 1];
            segment = parent;
        }
        Ok(())
    }

    /// Store the remaining groups and return the root digest and the size of the file.
    pub(crate) fn finish(
        mut self,
        store: &mut dyn FnMut(&Recipe) -> Result<[u8; DIGEST_SIZE]>,
    ) -> Result<([u8; DIGEST_SIZE], u64)> {
        let mut level = 0;
        while level < self.levels.len() {
            let is_top = level + 1 == self.levels.len();
            // One group below makes one span here. That group is the root.
            if is_top && let [RecipeSegment::Span { digest, .. }] = self.levels[level].as_slice() {
                return Ok((*digest, self.total_size));
            }
            if !self.levels[level].is_empty() {
                let (_, parent) = self.close(level, store)?;
                if is_top {
                    self.levels.push(Vec::new());
                }
                self.levels[level + 1].push(parent);
            }
            level += 1;
        }
        Err(StoreError::format(
            FormatErrorKind::EmptyRecipe,
            "cannot build chunked SRR1 recipe from an empty stream",
        ))
    }

    /// Store the group of `level` and return its digest and the span that names it.
    fn close(
        &mut self,
        level: usize,
        store: &mut dyn FnMut(&Recipe) -> Result<[u8; DIGEST_SIZE]>,
    ) -> Result<([u8; DIGEST_SIZE], RecipeSegment)> {
        let segments = std::mem::take(&mut self.levels[level]);
        let total = segments
            .iter()
            .fold(0u64, |sum, segment| sum.saturating_add(segment.span_len()));
        let recipe = Recipe::new(total, segments, Some(self.chunker.to_owned()))?;
        let digest = store(&recipe)?;
        Ok((digest, RecipeSegment::span(digest, total)?))
    }
}
