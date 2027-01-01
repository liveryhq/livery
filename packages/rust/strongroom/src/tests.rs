#[cfg(feature = "fs")]
use super::internals::*;
use super::*;
#[cfg(feature = "fs")]
use crate::annotation::{MAGIC_ANNOTATION, validate_prefix};
#[cfg(feature = "fs")]
use crate::batch::*;
#[cfg(feature = "fs")]
use crate::bundle::*;
#[cfg(feature = "fs")]
use crate::casefold::*;
#[cfg(feature = "fs")]
use crate::compact::*;
#[cfg(feature = "fs")]
use crate::compression::DEFAULT_MAX_PACK_ENTRY_BYTES;
#[cfg(all(feature = "fs", feature = "zstd"))]
use crate::compression::MAX_DELTA_WINDOW_BYTES;
#[cfg(feature = "fs")]
use crate::dag::*;
#[cfg(feature = "fs")]
use crate::diff::*;
#[cfg(all(feature = "fs", feature = "blake3"))]
use crate::digest::{BAO_CHUNK_LEN, Blake3OutboardState};
#[cfg(feature = "fs")]
use crate::escape::validate_name;
#[cfg(feature = "fs")]
use crate::manifest::LAYOUT_VERSION;
#[cfg(feature = "fs")]
use crate::merge::*;
#[cfg(feature = "fs")]
use crate::midx::*;
#[cfg(feature = "fs")]
use crate::midx_store::*;
#[cfg(feature = "fs")]
use crate::objects::*;
#[cfg(feature = "fs")]
use crate::pack::*;
#[cfg(feature = "fs")]
use crate::prolly::*;
#[cfg(feature = "fs")]
use crate::prolly_map::*;
#[cfg(feature = "fs")]
use crate::recipe::*;
use crate::records::*;
#[cfg(feature = "fs")]
use crate::refs::*;
#[cfg(feature = "fs")]
use crate::sweep::*;
#[cfg(feature = "fs")]
use crate::tier::*;
#[cfg(feature = "fs")]
use crate::tree::{
    MAGIC_TREE, MAX_FLAT_TREE_BYTES, MAX_FLAT_TREE_ENTRIES, check_symlink_target,
    validate_conflict_terms,
};
#[cfg(feature = "fs")]
use crate::version::MAGIC_VERSION;
#[cfg(feature = "fs")]
use crate::views::*;

#[cfg(feature = "fs")]
mod codecs;
#[cfg(feature = "fs")]
mod engine;
#[cfg(feature = "fs")]
mod fetching;
#[cfg(all(feature = "fs", feature = "zstd"))]
mod input;
#[cfg(feature = "fs")]
mod lifecycle;
#[cfg(feature = "fs")]
mod staging;
#[cfg(feature = "fs")]
mod store;
#[cfg(feature = "fs")]
mod trees;
#[cfg(feature = "fs")]
mod view_internals;

/// Undo the read-only seal on `path`, so a test can damage it.
#[cfg(feature = "fs")]
fn make_writable(path: &std::path::Path) {
    let mut perms = std::fs::metadata(path).expect("stat").permissions();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        perms.set_mode(0o644);
    }
    #[cfg(not(unix))]
    #[expect(clippy::permissions_set_readonly_false)]
    {
        perms.set_readonly(false);
    }
    std::fs::set_permissions(path, perms).expect("chmod");
}

#[test]
fn fastcdc_gear_table_matches_pinned_sha256() {
    assert_eq!(
        chunkers::gear_table_sha256_hex(),
        "9df0a720752a7d211fdebaf39bed01610983756fc340a1cfef41052b7356ae73"
    );
}

#[test]
fn digest_parse_and_ordering() {
    let d_sha = digest_of(b"abc", Algorithm::Sha256).unwrap();
    assert_eq!(d_sha.algorithm(), Algorithm::Sha256);
    assert_eq!(Digest::parse(&d_sha.to_string()).unwrap(), d_sha);
    assert_eq!(d_sha.path_parts().0, "sha256");
    assert_eq!(d_sha.path_parts().1.len(), 2);
    assert_eq!(d_sha.path_parts().2.len(), 62);

    assert_eq!(
        Digest::parse("not-a-digest").unwrap_err().code(),
        "invalid_digest"
    );
    assert_eq!(
        Digest::parse("md5:abcd").unwrap_err().code(),
        "unknown_algorithm"
    );
    assert_eq!(
        Digest::parse("sha256:ABCD").unwrap_err().code(),
        "invalid_digest"
    );

    #[cfg(feature = "blake3")]
    {
        let d_b3 = digest_of(b"abc", Algorithm::Blake3).unwrap();
        assert!(d_b3 < d_sha);
    }
}

#[test]
fn stat_cache_roundtrip_and_lossy_fallback() {
    let mut cache = StatCache {
        synced_at_ns: 123_456_789,
        entries: std::collections::BTreeMap::new(),
    };
    cache.entries.insert(
        "src/lib.rs".to_owned(),
        StatCacheEntry {
            size: 42,
            mtime_ns: 1000,
            ctime_ns: 1001,
            ino: 7,
            digest: [0xAB; 32],
            executable: false,
            chunked: false,
        },
    );
    let encoded = cache.encode();
    let decoded = StatCache::decode_lossy(&encoded).unwrap();
    assert_eq!(decoded, cache);
    assert!(StatCache::decode_lossy(b"\xff").is_none());
}
