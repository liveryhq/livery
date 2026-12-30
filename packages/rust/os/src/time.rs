//! Zero-dependency, formally verified 20-byte RFC 3339 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`).
//!
//! [`UtcTimestamp`] validates and formats exact 20-byte ASCII proleptic Gregorian UTC
//! timestamps across `0000-01-01T00:00:00Z ..= 9999-12-31T23:59:59Z` with an exact,
//! order-preserving bijection onto Unix epoch seconds (`MIN_UNIX_SECS ..= MAX_UNIX_SECS`).

#![forbid(unsafe_code)]

use std::borrow::Borrow;
use std::fmt;
use std::str::FromStr;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::error::{OsError, Result};

pub(crate) const UTC_TIMESTAMP_LEN: usize = 20;
pub(crate) const MIN_UNIX_SECS: i64 = -62_167_219_200;
pub(crate) const MAX_UNIX_SECS: i64 = 253_402_300_799;

pub(crate) const ERA_DAYS: u32 = 146_097;
/// Days from `0000-01-01` shifted forward by one 400-year era (`146_097 - 60 = 146_037`)
/// so `0000-01-01 ..= 9999-12-31` uses strictly unsigned 16/32-bit Hinnant arithmetic.
pub(crate) const ERA_SHIFT_DAYS: u32 = ERA_DAYS - 60;
/// Day index of `9999-12-31` relative to `0000-01-01`.
#[cfg(kani)]
pub(crate) const MAX_DAYS_SINCE_0000: u32 = 3_652_424;

/// Return `true` when proleptic Gregorian `year` is a leap year.
#[inline]
pub(crate) const fn is_leap_year(year: u16) -> bool {
    if (year & 3) != 0 {
        return false;
    }
    let century = (((year as u64) * 42_949_673) >> 32) as u16;
    if century * 100 != year {
        return true;
    }
    (century & 3) == 0
}

/// Return the number of days in `month` (`1..=12`) of proleptic Gregorian `year`, or `0`
/// if `month` is outside `1..=12`.
#[inline]
pub(crate) const fn days_in_month(year: u16, month: u8) -> u8 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if is_leap_year(year) {
                29
            } else {
                28
            }
        }
        _ => 0,
    }
}

#[inline]
const fn parse_ascii_digit(byte: u8) -> Option<u8> {
    if byte >= b'0' && byte <= b'9' {
        Some(byte - b'0')
    } else {
        None
    }
}

/// Canonical 20-byte ASCII RFC 3339 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`).
///
/// Bytewise lexicographic ordering on [`UtcTimestamp`] is identical to chronological
/// ordering on [`UtcTimestamp::to_unix_secs`] across the entire `0000..=9999` domain.
#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct UtcTimestamp([u8; UTC_TIMESTAMP_LEN]);

impl UtcTimestamp {
    /// Exact byte length of a canonical Livery UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`).
    pub const LEN: usize = UTC_TIMESTAMP_LEN;

    /// Minimum representable Unix epoch timestamp (`0000-01-01T00:00:00Z`).
    pub const MIN_UNIX_SECS: i64 = MIN_UNIX_SECS;

    /// Maximum representable Unix epoch timestamp (`9999-12-31T23:59:59Z`).
    pub const MAX_UNIX_SECS: i64 = MAX_UNIX_SECS;

    /// Unix epoch (`1970-01-01T00:00:00Z`, `0` seconds).
    pub const UNIX_EPOCH: Self = Self(*b"1970-01-01T00:00:00Z");

    /// Minimum representable UTC timestamp (`0000-01-01T00:00:00Z`).
    pub const MIN: Self = Self(*b"0000-01-01T00:00:00Z");

    /// Maximum representable UTC timestamp (`9999-12-31T23:59:59Z`).
    pub const MAX: Self = Self(*b"9999-12-31T23:59:59Z");

    /// Validate `bytes` as an exact 20-byte ASCII `YYYY-MM-DDTHH:MM:SSZ` timestamp with
    /// zero loops and zero heap allocations.
    pub(crate) const fn parse_bytes_const(bytes: &[u8]) -> std::result::Result<Self, &'static str> {
        if bytes.len() != UTC_TIMESTAMP_LEN {
            return Err("expected exact 20-byte YYYY-MM-DDTHH:MM:SSZ UTC timestamp");
        }
        if bytes[4] != b'-' || bytes[7] != b'-' {
            return Err("expected '-' date separators at byte offsets 4 and 7");
        }
        if bytes[10] != b'T' {
            return Err("expected uppercase 'T' separator at byte offset 10");
        }
        if bytes[13] != b':' || bytes[16] != b':' {
            return Err("expected ':' time separators at byte offsets 13 and 16");
        }
        if bytes[19] != b'Z' {
            return Err("expected uppercase 'Z' UTC designator at byte offset 19");
        }

        let (
            Some(y0),
            Some(y1),
            Some(y2),
            Some(y3),
            Some(m0),
            Some(m1),
            Some(d0),
            Some(d1),
            Some(h0),
            Some(h1),
            Some(min0),
            Some(min1),
            Some(s0),
            Some(s1),
        ) = (
            parse_ascii_digit(bytes[0]),
            parse_ascii_digit(bytes[1]),
            parse_ascii_digit(bytes[2]),
            parse_ascii_digit(bytes[3]),
            parse_ascii_digit(bytes[5]),
            parse_ascii_digit(bytes[6]),
            parse_ascii_digit(bytes[8]),
            parse_ascii_digit(bytes[9]),
            parse_ascii_digit(bytes[11]),
            parse_ascii_digit(bytes[12]),
            parse_ascii_digit(bytes[14]),
            parse_ascii_digit(bytes[15]),
            parse_ascii_digit(bytes[17]),
            parse_ascii_digit(bytes[18]),
        )
        else {
            return Err("expected ASCII digits 0-9 in timestamp fields");
        };

        let year = (y0 as u16) * 1000 + (y1 as u16) * 100 + (y2 as u16) * 10 + (y3 as u16);
        let month = m0 * 10 + m1;
        let day = d0 * 10 + d1;
        let hour = h0 * 10 + h1;
        let minute = min0 * 10 + min1;
        let second = s0 * 10 + s1;

        if month < 1 || month > 12 {
            return Err("month out of 01..=12 range");
        }
        let max_day = days_in_month(year, month);
        if day < 1 || day > max_day {
            return Err("day out of range for year and month");
        }
        if hour > 23 {
            return Err("hour out of 00..=23 range");
        }
        if minute > 59 {
            return Err("minute out of 00..=59 range");
        }
        if second > 59 {
            return Err("second out of 00..=59 range (leap seconds are not permitted)");
        }

        Ok(Self([
            bytes[0], bytes[1], bytes[2], bytes[3], b'-', bytes[5], bytes[6], b'-', bytes[8],
            bytes[9], b'T', bytes[11], bytes[12], b':', bytes[14], bytes[15], b':', bytes[17],
            bytes[18], b'Z',
        ]))
    }

    /// Convert Unix epoch seconds (`MIN_UNIX_SECS ..= MAX_UNIX_SECS`) to a
    /// [`UtcTimestamp`] in `const` contexts, returning `None` outside `0000..=9999`.
    pub(crate) const fn from_unix_secs_const(secs: i64) -> Option<Self> {
        let Some((days_since_0000, sod)) = split_unix_secs(secs) else {
            return None;
        };
        let (hour, minute, second) = hms_from_sod(sod);
        let (era_plus_1, doe) = split_era_0000(days_since_0000);
        let (year, month, day) = civil_from_era_doe(era_plus_1, doe);
        Some(format_components(year, month, day, hour, minute, second))
    }

    /// Convert this timestamp to Unix epoch seconds (`MIN_UNIX_SECS ..= MAX_UNIX_SECS`).
    #[inline]
    pub const fn to_unix_secs(self) -> i64 {
        let (era_plus_1, doe) = era_doe_from_civil(self.year(), self.month(), self.day());
        let days_since_0000 = era_plus_1 * ERA_DAYS + doe - ERA_SHIFT_DAYS;
        let sod = sod_from_hms(self.hour(), self.minute(), self.second());
        join_unix_secs(days_since_0000, sod)
    }

    /// Parse a `&str` as a canonical 20-byte `YYYY-MM-DDTHH:MM:SSZ` UTC timestamp.
    pub fn parse(s: &str) -> Result<Self> {
        match Self::parse_bytes_const(s.as_bytes()) {
            Ok(ts) => Ok(ts),
            Err(reason) => Err(OsError::InvalidTimestamp {
                value: s.to_owned(),
                reason,
            }),
        }
    }

    /// Parse raw bytes as a canonical 20-byte `YYYY-MM-DDTHH:MM:SSZ` UTC timestamp.
    pub fn from_bytes(bytes: &[u8]) -> Result<Self> {
        match Self::parse_bytes_const(bytes) {
            Ok(ts) => Ok(ts),
            Err(reason) => Err(OsError::InvalidTimestamp {
                value: String::from_utf8_lossy(bytes).into_owned(),
                reason,
            }),
        }
    }

    /// Construct a [`UtcTimestamp`] from Unix epoch seconds.
    pub fn from_unix_secs(secs: i64) -> Result<Self> {
        match Self::from_unix_secs_const(secs) {
            Some(ts) => Ok(ts),
            None => Err(OsError::InvalidTimestamp {
                value: secs.to_string(),
                reason: "Unix seconds outside 0000-01-01T00:00:00Z..=9999-12-31T23:59:59Z range",
            }),
        }
    }

    /// Convert a [`SystemTime`] to a whole-second [`UtcTimestamp`], flooring sub-second
    /// nanoseconds consistently on both sides of `1970-01-01T00:00:00Z`.
    pub fn from_system_time(time: SystemTime) -> Result<Self> {
        let delta = match time.duration_since(UNIX_EPOCH) {
            Ok(after) => Ok(after),
            Err(err) => Err(err.duration()),
        };
        let secs = system_time_delta_to_unix_secs(delta)?;
        Self::from_unix_secs(secs)
    }

    /// Return the current wall-clock UTC time as a 20-byte [`UtcTimestamp`].
    #[inline]
    pub fn now() -> Result<Self> {
        Self::from_system_time(SystemTime::now())
    }

    /// Add `delta_secs` (positive or negative) to this timestamp, returning
    /// [`OsError::InvalidTimestamp`] on `i64` overflow or out-of-range result.
    pub fn checked_add_secs(self, delta_secs: i64) -> Result<Self> {
        let Some(sum) = self.to_unix_secs().checked_add(delta_secs) else {
            return Err(OsError::InvalidTimestamp {
                value: format!("{} + {delta_secs}s", self.as_str()),
                reason: "timestamp addition overflowed i64 Unix seconds",
            });
        };
        Self::from_unix_secs(sum)
    }

    /// Return the 4-digit proleptic Gregorian year (`0..=9999`).
    #[inline]
    pub const fn year(self) -> u16 {
        ((self.0[0] - b'0') as u16) * 1000
            + ((self.0[1] - b'0') as u16) * 100
            + ((self.0[2] - b'0') as u16) * 10
            + ((self.0[3] - b'0') as u16)
    }

    /// Return the 1-indexed month (`1..=12`).
    #[inline]
    pub const fn month(self) -> u8 {
        (self.0[5] - b'0') * 10 + (self.0[6] - b'0')
    }

    /// Return the 1-indexed day of month (`1..=31`).
    #[inline]
    pub const fn day(self) -> u8 {
        (self.0[8] - b'0') * 10 + (self.0[9] - b'0')
    }

    /// Return the UTC hour (`0..=23`).
    #[inline]
    pub const fn hour(self) -> u8 {
        (self.0[11] - b'0') * 10 + (self.0[12] - b'0')
    }

    /// Return the UTC minute (`0..=59`).
    #[inline]
    pub const fn minute(self) -> u8 {
        (self.0[14] - b'0') * 10 + (self.0[15] - b'0')
    }

    /// Return the UTC second (`0..=59`).
    #[inline]
    pub const fn second(self) -> u8 {
        (self.0[17] - b'0') * 10 + (self.0[18] - b'0')
    }

    /// Borrow the underlying 20-byte ASCII array.
    #[inline]
    pub const fn as_bytes(&self) -> &[u8; UTC_TIMESTAMP_LEN] {
        &self.0
    }

    /// Consume and return the 20-byte ASCII array.
    #[inline]
    pub const fn into_bytes(self) -> [u8; UTC_TIMESTAMP_LEN] {
        self.0
    }

    /// Borrow the 20-character ASCII `&str` (`YYYY-MM-DDTHH:MM:SSZ`).
    #[inline]
    pub fn as_str(&self) -> &str {
        core::str::from_utf8(&self.0).expect("validated 20-byte ASCII")
    }
}

#[inline]
pub(crate) const fn div_675_u21(x: u32) -> u32 {
    // Exact floor division `x / 675` for all `x < 1_382_400` (`675 * 2048`).
    (((x as u64) * 1_590_729) >> 30) as u32
}

#[inline]
pub(crate) const fn split_unix_secs(secs: i64) -> Option<(u32, u32)> {
    if secs < MIN_UNIX_SECS || secs > MAX_UNIX_SECS {
        return None;
    }
    // `86_400 = 128 * 675`. Splitting `q7 = offset_secs >> 7` (`<= 2_465_386_874`) into
    // two 11-bit quotient stages via `div_675_u21` avoids 64-bit multiplier chains.
    let offset_secs = (secs - MIN_UNIX_SECS) as u64;
    let q7 = (offset_secs >> 7) as u32;
    let top = q7 >> 11;
    let q_hi = div_675_u21(top);
    let r_hi = top - q_hi * 675;
    let rem_hi = (r_hi << 11) | (q7 & 0x7FF);
    let q_lo = div_675_u21(rem_hi);
    let r_lo = rem_hi - q_lo * 675;
    let days_since_0000 = (q_hi << 11) | q_lo;
    let sod = (r_lo << 7) | ((offset_secs & 0x7F) as u32);
    Some((days_since_0000, sod))
}

#[inline]
pub(crate) const fn join_unix_secs(days_since_0000: u32, sod: u32) -> i64 {
    MIN_UNIX_SECS + (days_since_0000 as i64) * 86_400 + (sod as i64)
}

#[inline]
pub(crate) const fn split_era_0000(days_since_0000: u32) -> (u32, u32) {
    let z_shifted = days_since_0000 + ERA_SHIFT_DAYS;
    let era_plus_1 = (((z_shifted as u64) * 3_762_951) >> 39) as u32;
    (era_plus_1, z_shifted - era_plus_1 * ERA_DAYS)
}

#[inline]
pub(crate) const fn hms_from_sod(sod: u32) -> (u8, u8, u8) {
    let hour_u32 = (((sod as u64) * 37_283) >> 27) as u32;
    let rem = sod - hour_u32 * 3_600;
    let min_u32 = (rem * 2_185) >> 17;
    let sec_u32 = rem - min_u32 * 60;
    (hour_u32 as u8, min_u32 as u8, sec_u32 as u8)
}

#[inline]
pub(crate) const fn sod_from_hms(hour: u8, minute: u8, second: u8) -> u32 {
    (hour as u32) * 3_600 + (minute as u32) * 60 + (second as u32)
}

#[inline]
pub(crate) const fn civil_from_era_doe(era_plus_1: u32, doe: u32) -> (u16, u8, u8) {
    let div_1460 = (((doe as u64) * 45_965) >> 26) as u32;
    let div_36524 = (((doe as u64) * 940_745) >> 35) as u32;
    let div_146096 = (doe == 146_096) as u32;
    let yoe_num = doe - div_1460 + div_36524 - div_146096;
    let yoe = (((yoe_num as u64) * 45_965) >> 24) as u32;
    let yoe_div_100 = (yoe * 5_243) >> 19;
    let doy = doe - (365 * yoe + (yoe >> 2) - yoe_div_100);
    let mp = ((5 * doy + 2) * 857) >> 17;
    let mp_term = ((153 * mp + 2) * 1_639) >> 13;
    let day = (doy - mp_term + 1) as u8;
    let month = (if mp < 10 { mp + 3 } else { mp - 9 }) as u8;
    let year = (yoe + era_plus_1 * 400 + if month <= 2 { 1 } else { 0 } - 400) as u16;
    (year, month, day)
}

#[inline]
pub(crate) const fn era_doe_from_civil(year: u16, month: u8, day: u8) -> (u32, u32) {
    let y_shifted = (year as u32) + 400 - if month <= 2 { 1 } else { 0 };
    let era_plus_1 = (y_shifted * 5_243) >> 21;
    let yoe = y_shifted - era_plus_1 * 400;
    let m = month as u32;
    let d = day as u32;
    let mp = if m > 2 { m - 3 } else { m + 9 };
    let doy = (((153 * mp + 2) * 1_639) >> 13) + d - 1;
    let yoe_div_100 = (yoe * 5_243) >> 19;
    let doe = yoe * 365 + (yoe >> 2) - yoe_div_100 + doy;
    (era_plus_1, doe)
}

#[inline]
pub(crate) const fn format_components(
    year: u16,
    month: u8,
    day: u8,
    hour: u8,
    minute: u8,
    second: u8,
) -> UtcTimestamp {
    let y_d0 = (((year as u32) * 8_389) >> 23) as u16;
    let y_r0 = year - y_d0 * 1000;
    let y_d1 = (((y_r0 as u32) * 5_243) >> 19) as u16;
    let y_r1 = y_r0 - y_d1 * 100;
    let y_d2 = (((y_r1 as u32) * 103) >> 10) as u16;
    let y_d3 = y_r1 - y_d2 * 10;

    let m_d0 = (((month as u32) * 103) >> 10) as u8;
    let d_d0 = (((day as u32) * 103) >> 10) as u8;
    let h_d0 = (((hour as u32) * 103) >> 10) as u8;
    let min_d0 = (((minute as u32) * 103) >> 10) as u8;
    let s_d0 = (((second as u32) * 103) >> 10) as u8;

    UtcTimestamp([
        b'0' + (y_d0 as u8),
        b'0' + (y_d1 as u8),
        b'0' + (y_d2 as u8),
        b'0' + (y_d3 as u8),
        b'-',
        b'0' + m_d0,
        b'0' + (month - m_d0 * 10),
        b'-',
        b'0' + d_d0,
        b'0' + (day - d_d0 * 10),
        b'T',
        b'0' + h_d0,
        b'0' + (hour - h_d0 * 10),
        b':',
        b'0' + min_d0,
        b'0' + (minute - min_d0 * 10),
        b':',
        b'0' + s_d0,
        b'0' + (second - s_d0 * 10),
        b'Z',
    ])
}

pub(crate) fn system_time_delta_to_unix_secs(
    delta: std::result::Result<Duration, Duration>,
) -> Result<i64> {
    match delta {
        Ok(after) => i64::try_from(after.as_secs()).map_err(|_| OsError::InvalidTimestamp {
            value: after.as_secs().to_string(),
            reason: "SystemTime exceeds i64 Unix seconds",
        }),
        Err(before) => {
            let floor_secs = i128::from(before.as_secs()) + i128::from(before.subsec_nanos() > 0);
            i64::try_from(-floor_secs).map_err(|_| OsError::InvalidTimestamp {
                value: format!("-{floor_secs}"),
                reason: "SystemTime precedes i64 Unix seconds",
            })
        }
    }
}

impl fmt::Display for UtcTimestamp {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl fmt::Debug for UtcTimestamp {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "UtcTimestamp({:?})", self.as_str())
    }
}

impl FromStr for UtcTimestamp {
    type Err = OsError;

    #[inline]
    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
    }
}

impl AsRef<str> for UtcTimestamp {
    #[inline]
    fn as_ref(&self) -> &str {
        self.as_str()
    }
}

impl AsRef<[u8]> for UtcTimestamp {
    #[inline]
    fn as_ref(&self) -> &[u8] {
        &self.0
    }
}

impl Borrow<str> for UtcTimestamp {
    #[inline]
    fn borrow(&self) -> &str {
        self.as_str()
    }
}

const _: () = {
    assert!(UtcTimestamp::UNIX_EPOCH.to_unix_secs() == 0);
    assert!(UtcTimestamp::MIN.to_unix_secs() == MIN_UNIX_SECS);
    assert!(UtcTimestamp::MAX.to_unix_secs() == MAX_UNIX_SECS);
};
