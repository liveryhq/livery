use alloc::collections::BTreeMap;
use alloc::string::String;
use alloc::vec::Vec;
use core::ops::Index;

use crate::error::CodecError;
use crate::float::canonical_f64_bits;
use crate::{INT_MAX, INT_MIN, SMALL_DEPTH, canonical_key_cmp};

/// A CBOR map whose unique text keys stay sorted in canonical encoded byte order.
#[derive(Clone, Debug, Default)]
pub struct Map {
    entries: Vec<(String, Value)>,
}

impl Map {
    /// Create an empty map.
    #[inline]
    pub fn new() -> Self {
        Self {
            entries: Vec::new(),
        }
    }

    /// Create an empty map with reserved space for `capacity` entries.
    #[inline]
    pub fn with_capacity(capacity: usize) -> Self {
        Self {
            entries: Vec::with_capacity(capacity),
        }
    }

    /// Return the number of entries in the map.
    #[inline]
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    /// Return `true` when the map has no entries.
    #[inline]
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    /// Return the value associated with `key`, if present.
    #[inline]
    pub fn get(&self, key: &str) -> Option<&Value> {
        let index = self
            .entries
            .binary_search_by(|(candidate, _)| {
                canonical_key_cmp(candidate.as_bytes(), key.as_bytes())
            })
            .ok()?;
        Some(&self.entries[index].1)
    }

    /// Return `true` when `key` is present in the map.
    #[inline]
    pub fn contains_key(&self, key: &str) -> bool {
        self.get(key).is_some()
    }

    /// Insert or replace `key` while keeping canonical key order.
    ///
    /// Returns the previous value when `key` was already present.
    pub fn insert(&mut self, key: impl Into<String>, value: Value) -> Option<Value> {
        let key = key.into();
        match self.entries.binary_search_by(|(candidate, _)| {
            canonical_key_cmp(candidate.as_bytes(), key.as_bytes())
        }) {
            Ok(index) => Some(core::mem::replace(&mut self.entries[index].1, value)),
            Err(index) => {
                self.entries.insert(index, (key, value));
                None
            }
        }
    }

    /// Remove `key` from the map, returning its value if present.
    pub fn remove(&mut self, key: &str) -> Option<Value> {
        let index = self
            .entries
            .binary_search_by(|(candidate, _)| {
                canonical_key_cmp(candidate.as_bytes(), key.as_bytes())
            })
            .ok()?;
        Some(self.entries.remove(index).1)
    }

    /// Return the entries as a slice sorted in canonical key order.
    #[inline]
    pub fn as_slice(&self) -> &[(String, Value)] {
        &self.entries
    }

    /// Iterate over `(&str, &Value)` pairs in canonical key order.
    #[inline]
    pub fn iter(&self) -> impl ExactSizeIterator<Item = (&str, &Value)> {
        self.entries
            .iter()
            .map(|(key, value)| (key.as_str(), value))
    }

    /// Consume the map and return its `(String, Value)` entries in canonical key order
    /// without cloning or reallocating.
    #[inline]
    pub fn into_entries(mut self) -> Vec<(String, Value)> {
        core::mem::take(&mut self.entries)
    }

    /// Append an entry that the decoder already proved sorts strictly after the last key.
    #[inline]
    pub(crate) fn push_sorted_unchecked(&mut self, key: String, value: Value) {
        self.entries.push((key, value));
    }
}

impl PartialEq for Map {
    fn eq(&self, other: &Self) -> bool {
        eq_maps_iterative(self.as_slice(), other.as_slice())
    }
}

impl Eq for Map {}

impl Index<&str> for Map {
    type Output = Value;

    fn index(&self, key: &str) -> &Self::Output {
        self.get(key).expect("no entry found for key")
    }
}

impl<K, V> FromIterator<(K, V)> for Map
where
    K: Into<String>,
    V: Into<Value>,
{
    fn from_iter<I: IntoIterator<Item = (K, V)>>(iter: I) -> Self {
        let mut entries: Vec<(String, Value)> = iter
            .into_iter()
            .map(|(key, value)| (key.into(), value.into()))
            .collect();
        entries.sort_by(|(lhs, _), (rhs, _)| canonical_key_cmp(lhs.as_bytes(), rhs.as_bytes()));
        // Stable sort preserves insertion order among duplicate keys; keeping `second`
        // (and overwriting `first`) implements last-wins semantics in O(n log n).
        entries.dedup_by(|later, earlier| {
            if later.0 == earlier.0 {
                earlier.1 = core::mem::take(&mut later.1);
                true
            } else {
                false
            }
        });
        Self { entries }
    }
}

impl From<BTreeMap<String, Value>> for Map {
    fn from(tree: BTreeMap<String, Value>) -> Self {
        let mut entries: Vec<(String, Value)> = tree.into_iter().collect();
        entries.sort_by(|(lhs, _), (rhs, _)| canonical_key_cmp(lhs.as_bytes(), rhs.as_bytes()));
        Self { entries }
    }
}

impl IntoIterator for Map {
    type Item = (String, Value);
    type IntoIter = alloc::vec::IntoIter<(String, Value)>;

    fn into_iter(mut self) -> Self::IntoIter {
        core::mem::take(&mut self.entries).into_iter()
    }
}

impl<'a> IntoIterator for &'a Map {
    type Item = (&'a str, &'a Value);
    type IntoIter = core::iter::Map<
        core::slice::Iter<'a, (String, Value)>,
        fn(&'a (String, Value)) -> (&'a str, &'a Value),
    >;

    fn into_iter(self) -> Self::IntoIter {
        self.entries
            .iter()
            .map(|(key, value)| (key.as_str(), value))
    }
}

#[cfg(not(kani))]
impl Drop for Map {
    fn drop(&mut self) {
        if self.entries.is_empty() {
            return;
        }
        let mut work = Vec::new();
        for (_, value) in self.entries.drain(..) {
            push_nested_children(value, &mut work);
        }
        drain_drop_worklist(work);
    }
}

/// Any value this crate can encode, held in memory.
#[derive(Clone, Debug, Default)]
pub enum Value {
    /// CBOR `null` (`0xf6`).
    #[default]
    Null,
    /// CBOR `false` (`0xf4`) or `true` (`0xf5`).
    Bool(bool),
    /// CBOR unsigned or negative integer within `-2^64 ..= 2^64 - 1`.
    Int(i128),
    /// CBOR IEEE 754 float preserving `-0.0` vs `+0.0` and canonical `NaN`.
    Float(f64),
    /// CBOR byte string (major type 2).
    Bytes(Vec<u8>),
    /// CBOR UTF-8 text string (major type 3).
    Text(String),
    /// CBOR definite-length array (major type 4).
    Array(Vec<Value>),
    /// CBOR definite-length map with canonically sorted unique text keys (major type 5).
    Map(Map),
}

impl Value {
    /// Construct a `Value::Int` after checking the 65-bit CBOR range.
    pub fn try_int(value: i128) -> Result<Self, CodecError> {
        if !(INT_MIN..=INT_MAX).contains(&value) {
            return Err(CodecError::IntegerOutOfRange { value });
        }
        Ok(Self::Int(value))
    }

    /// Return `true` when this value is [`Value::Null`].
    #[inline]
    pub fn is_null(&self) -> bool {
        matches!(self, Self::Null)
    }

    /// Return the boolean payload when this value is [`Value::Bool`].
    #[inline]
    pub fn as_bool(&self) -> Option<bool> {
        match self {
            Self::Bool(value) => Some(*value),
            _ => None,
        }
    }

    /// Return the integer payload when this value is [`Value::Int`].
    #[inline]
    pub fn as_i128(&self) -> Option<i128> {
        match self {
            Self::Int(value) => Some(*value),
            _ => None,
        }
    }

    /// Return the integer as `u64` when it is [`Value::Int`] and fits in `u64`.
    #[inline]
    pub fn as_u64(&self) -> Option<u64> {
        self.as_i128().and_then(|value| u64::try_from(value).ok())
    }

    /// Return the integer as `i64` when it is [`Value::Int`] and fits in `i64`.
    #[inline]
    pub fn as_i64(&self) -> Option<i64> {
        self.as_i128().and_then(|value| i64::try_from(value).ok())
    }

    /// Return the float payload when this value is [`Value::Float`].
    #[inline]
    pub fn as_f64(&self) -> Option<f64> {
        match self {
            Self::Float(value) => Some(*value),
            _ => None,
        }
    }

    /// Return the byte slice when this value is [`Value::Bytes`].
    #[inline]
    pub fn as_bytes(&self) -> Option<&[u8]> {
        match self {
            Self::Bytes(bytes) => Some(bytes.as_slice()),
            _ => None,
        }
    }

    /// Return the text slice when this value is [`Value::Text`].
    #[inline]
    pub fn as_str(&self) -> Option<&str> {
        match self {
            Self::Text(text) => Some(text.as_str()),
            _ => None,
        }
    }

    /// Return the element slice when this value is [`Value::Array`].
    #[inline]
    pub fn as_array(&self) -> Option<&[Value]> {
        match self {
            Self::Array(items) => Some(items.as_slice()),
            _ => None,
        }
    }

    /// Return the map reference when this value is [`Value::Map`].
    #[inline]
    pub fn as_map(&self) -> Option<&Map> {
        match self {
            Self::Map(map) => Some(map),
            _ => None,
        }
    }

    /// Consume this value and move out the owned byte buffer when it is [`Value::Bytes`].
    #[inline]
    pub fn into_bytes(mut self) -> Option<Vec<u8>> {
        match &mut self {
            Self::Bytes(bytes) => Some(core::mem::take(bytes)),
            _ => None,
        }
    }

    /// Consume this value and move out the owned `String` when it is [`Value::Text`].
    #[inline]
    pub fn into_text(mut self) -> Option<String> {
        match &mut self {
            Self::Text(text) => Some(core::mem::take(text)),
            _ => None,
        }
    }

    /// Consume this value and move out the owned `Vec<Value>` when it is [`Value::Array`].
    #[inline]
    pub fn into_array(mut self) -> Option<Vec<Value>> {
        match &mut self {
            Self::Array(items) => Some(core::mem::take(items)),
            _ => None,
        }
    }

    /// Consume this value and move out the owned [`Map`] when it is [`Value::Map`].
    #[inline]
    pub fn into_map(mut self) -> Option<Map> {
        match &mut self {
            Self::Map(map) => Some(core::mem::take(map)),
            _ => None,
        }
    }
}

impl PartialEq for Value {
    fn eq(&self, other: &Self) -> bool {
        eq_values_iterative(self, other)
    }
}

impl Eq for Value {}

#[cfg(not(kani))]
impl Drop for Value {
    fn drop(&mut self) {
        let work = match self {
            Self::Array(items) if !items.is_empty() => core::mem::take(items),
            Self::Map(map) if !map.entries.is_empty() => {
                let entries = core::mem::take(&mut map.entries);
                let mut next = Vec::new();
                for (_, value) in entries {
                    push_nested_children(value, &mut next);
                }
                next
            }
            _ => return,
        };
        drain_drop_worklist(work);
    }
}

#[cfg(not(kani))]
fn push_nested_children(mut value: Value, work: &mut Vec<Value>) {
    match &mut value {
        Value::Array(items) if !items.is_empty() => {
            work.extend(core::mem::take(items));
        }
        Value::Map(map) if !map.entries.is_empty() => {
            let entries = core::mem::take(&mut map.entries);
            for (_, child) in entries {
                work.push(child);
            }
        }
        _ => {}
    }
}

#[cfg(not(kani))]
fn drain_drop_worklist(mut work: Vec<Value>) {
    while let Some(value) = work.pop() {
        push_nested_children(value, &mut work);
    }
}

#[derive(Copy, Clone)]
enum EqFrame<'a, 'b> {
    Array(&'a [Value], &'b [Value]),
    Map(&'a [(String, Value)], &'b [(String, Value)]),
}

enum EqStep<'a, 'b> {
    Done(bool),
    Push(EqFrame<'a, 'b>),
}

#[inline]
fn classify_eq<'a, 'b>(lhs: &'a Value, rhs: &'b Value) -> EqStep<'a, 'b> {
    match (lhs, rhs) {
        (Value::Null, Value::Null) => EqStep::Done(true),
        (Value::Bool(a), Value::Bool(b)) => EqStep::Done(a == b),
        (Value::Int(a), Value::Int(b)) => EqStep::Done(a == b),
        (Value::Float(a), Value::Float(b)) => {
            EqStep::Done(canonical_f64_bits(*a) == canonical_f64_bits(*b))
        }
        (Value::Bytes(a), Value::Bytes(b)) => EqStep::Done(a == b),
        (Value::Text(a), Value::Text(b)) => EqStep::Done(a == b),
        (Value::Array(a), Value::Array(b)) => {
            if a.len() != b.len() {
                EqStep::Done(false)
            } else if a.is_empty() {
                EqStep::Done(true)
            } else {
                EqStep::Push(EqFrame::Array(a.as_slice(), b.as_slice()))
            }
        }
        (Value::Map(a), Value::Map(b)) => {
            let la = a.as_slice();
            let lb = b.as_slice();
            if la.len() != lb.len() {
                EqStep::Done(false)
            } else if la.is_empty() {
                EqStep::Done(true)
            } else {
                EqStep::Push(EqFrame::Map(la, lb))
            }
        }
        _ => EqStep::Done(false),
    }
}

fn eq_maps_iterative(lhs: &[(String, Value)], rhs: &[(String, Value)]) -> bool {
    if lhs.len() != rhs.len() {
        return false;
    }
    if lhs.is_empty() {
        return true;
    }
    let mut inline = [EqFrame::Array(&[], &[]); SMALL_DEPTH];
    inline[0] = EqFrame::Map(lhs, rhs);
    eq_frames_inline(inline, 1)
}

fn eq_values_iterative(lhs: &Value, rhs: &Value) -> bool {
    match classify_eq(lhs, rhs) {
        EqStep::Done(equal) => equal,
        EqStep::Push(frame) => {
            let mut inline = [EqFrame::Array(&[], &[]); SMALL_DEPTH];
            inline[0] = frame;
            eq_frames_inline(inline, 1)
        }
    }
}

fn next_eq_pair<'a, 'b>(frame: &mut EqFrame<'a, 'b>) -> Option<(&'a Value, &'b Value)> {
    match frame {
        EqFrame::Array(lhs, rhs) => {
            let (l, lrest) = lhs.split_first()?;
            let (r, rrest) = rhs.split_first()?;
            *lhs = lrest;
            *rhs = rrest;
            Some((l, r))
        }
        EqFrame::Map(lhs, rhs) => {
            let ((lk, lv), lrest) = lhs.split_first()?;
            let ((rk, rv), rrest) = rhs.split_first()?;
            *lhs = lrest;
            *rhs = rrest;
            if lk != rk {
                static MISMATCH_LHS: Value = Value::Null;
                static MISMATCH_RHS: Value = Value::Bool(false);
                return Some((&MISMATCH_LHS, &MISMATCH_RHS));
            }
            Some((lv, rv))
        }
    }
}

fn eq_frames_inline<'a, 'b>(mut stack: [EqFrame<'a, 'b>; SMALL_DEPTH], mut sp: usize) -> bool {
    while sp > 0 {
        let Some((lhs, rhs)) = next_eq_pair(&mut stack[sp - 1]) else {
            sp -= 1;
            continue;
        };
        match classify_eq(lhs, rhs) {
            EqStep::Done(true) => {}
            EqStep::Done(false) => return false,
            EqStep::Push(frame) => {
                if sp == SMALL_DEPTH {
                    let mut heap = Vec::with_capacity(SMALL_DEPTH * 2);
                    heap.extend_from_slice(&stack[..sp]);
                    heap.push(frame);
                    return eq_frames_heap(heap);
                }
                stack[sp] = frame;
                sp += 1;
            }
        }
    }
    true
}

#[cold]
#[inline(never)]
fn eq_frames_heap(mut stack: Vec<EqFrame<'_, '_>>) -> bool {
    while let Some(top) = stack.last_mut() {
        let Some((lhs, rhs)) = next_eq_pair(top) else {
            stack.pop();
            continue;
        };
        match classify_eq(lhs, rhs) {
            EqStep::Done(true) => {}
            EqStep::Done(false) => return false,
            EqStep::Push(frame) => stack.push(frame),
        }
    }
    true
}

impl From<bool> for Value {
    fn from(value: bool) -> Self {
        Self::Bool(value)
    }
}

macro_rules! impl_from_int {
    ($($ty:ty),* $(,)?) => {
        $(
            impl From<$ty> for Value {
                fn from(value: $ty) -> Self {
                    Self::Int(i128::from(value))
                }
            }
        )*
    };
}

impl_from_int!(u8, u16, u32, u64, i8, i16, i32, i64);

impl From<usize> for Value {
    fn from(value: usize) -> Self {
        Self::Int(value as i128)
    }
}

impl From<isize> for Value {
    fn from(value: isize) -> Self {
        Self::Int(value as i128)
    }
}

impl From<f32> for Value {
    fn from(value: f32) -> Self {
        Self::Float(f64::from(value))
    }
}

impl From<f64> for Value {
    fn from(value: f64) -> Self {
        Self::Float(value)
    }
}

impl From<Vec<u8>> for Value {
    fn from(value: Vec<u8>) -> Self {
        Self::Bytes(value)
    }
}

impl From<&[u8]> for Value {
    fn from(value: &[u8]) -> Self {
        Self::Bytes(value.to_vec())
    }
}

impl From<String> for Value {
    fn from(value: String) -> Self {
        Self::Text(value)
    }
}

impl From<&str> for Value {
    fn from(value: &str) -> Self {
        Self::Text(String::from(value))
    }
}

impl From<Vec<Value>> for Value {
    fn from(value: Vec<Value>) -> Self {
        Self::Array(value)
    }
}

impl From<Map> for Value {
    fn from(value: Map) -> Self {
        Self::Map(value)
    }
}

impl From<BTreeMap<String, Value>> for Value {
    fn from(value: BTreeMap<String, Value>) -> Self {
        Self::Map(Map::from(value))
    }
}

impl TryFrom<Value> for bool {
    type Error = Value;

    #[inline]
    fn try_from(value: Value) -> Result<Self, Self::Error> {
        match value.as_bool() {
            Some(flag) => Ok(flag),
            None => Err(value),
        }
    }
}

impl TryFrom<Value> for i128 {
    type Error = Value;

    #[inline]
    fn try_from(value: Value) -> Result<Self, Self::Error> {
        match value.as_i128() {
            Some(num) => Ok(num),
            None => Err(value),
        }
    }
}

impl TryFrom<Value> for u64 {
    type Error = Value;

    #[inline]
    fn try_from(value: Value) -> Result<Self, Self::Error> {
        match value.as_u64() {
            Some(num) => Ok(num),
            None => Err(value),
        }
    }
}

impl TryFrom<Value> for i64 {
    type Error = Value;

    #[inline]
    fn try_from(value: Value) -> Result<Self, Self::Error> {
        match value.as_i64() {
            Some(num) => Ok(num),
            None => Err(value),
        }
    }
}

impl TryFrom<Value> for f64 {
    type Error = Value;

    #[inline]
    fn try_from(value: Value) -> Result<Self, Self::Error> {
        match value.as_f64() {
            Some(num) => Ok(num),
            None => Err(value),
        }
    }
}

impl TryFrom<Value> for Vec<u8> {
    type Error = Value;

    #[inline]
    fn try_from(mut value: Value) -> Result<Self, Self::Error> {
        if let Value::Bytes(bytes) = &mut value {
            Ok(core::mem::take(bytes))
        } else {
            Err(value)
        }
    }
}

impl TryFrom<Value> for String {
    type Error = Value;

    #[inline]
    fn try_from(mut value: Value) -> Result<Self, Self::Error> {
        if let Value::Text(text) = &mut value {
            Ok(core::mem::take(text))
        } else {
            Err(value)
        }
    }
}

impl TryFrom<Value> for Vec<Value> {
    type Error = Value;

    #[inline]
    fn try_from(mut value: Value) -> Result<Self, Self::Error> {
        if let Value::Array(items) = &mut value {
            Ok(core::mem::take(items))
        } else {
            Err(value)
        }
    }
}

impl TryFrom<Value> for Map {
    type Error = Value;

    #[inline]
    fn try_from(mut value: Value) -> Result<Self, Self::Error> {
        if let Value::Map(map) = &mut value {
            Ok(core::mem::take(map))
        } else {
            Err(value)
        }
    }
}

#[cfg(test)]
pub(crate) fn deep_nested_array(depth: usize, leaf: Value) -> Value {
    let mut current = leaf;
    for _ in 0..depth {
        current = Value::Array(alloc::vec![current]);
    }
    current
}
