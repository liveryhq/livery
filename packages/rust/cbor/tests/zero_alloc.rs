#![cfg(feature = "std")]

use std::alloc::{GlobalAlloc, Layout, System};
use std::cell::Cell;

use livery_cbor::{
    ConstWriter, Map, Reader, Token, Value, WalkReader, Writer, decode, encode, encode_into_slice,
    encoded_len,
};

struct CountingAlloc;

thread_local! {
    static ARMED: Cell<bool> = const { Cell::new(false) };
    static ALLOC_COUNT: Cell<usize> = const { Cell::new(0) };
    static REALLOC_COUNT: Cell<usize> = const { Cell::new(0) };
    static LIVE_BYTES: Cell<usize> = const { Cell::new(0) };
    static PEAK_BYTES: Cell<usize> = const { Cell::new(0) };
}

fn record_alloc(bytes: usize, is_realloc: bool) {
    let _ = ARMED.try_with(|armed| {
        if armed.get() {
            if is_realloc {
                let _ = REALLOC_COUNT.try_with(|c| c.set(c.get() + 1));
            } else {
                let _ = ALLOC_COUNT.try_with(|c| c.set(c.get() + 1));
            }
            let _ = LIVE_BYTES.try_with(|live| {
                let next = live.get().saturating_add(bytes);
                live.set(next);
                let _ = PEAK_BYTES.try_with(|peak| {
                    if next > peak.get() {
                        peak.set(next);
                    }
                });
            });
        }
    });
}

fn record_dealloc(bytes: usize) {
    let _ = ARMED.try_with(|armed| {
        if armed.get() {
            let _ = LIVE_BYTES.try_with(|live| {
                live.set(live.get().saturating_sub(bytes));
            });
        }
    });
}

#[expect(unsafe_code)]
// SAFETY: delegates every allocation call directly to `std::alloc::System` with the
// caller's unchanged pointer and layout invariants, updating only thread-local `Cell`s.
unsafe impl GlobalAlloc for CountingAlloc {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        record_alloc(layout.size(), false);
        // SAFETY: forwarded verbatim from the caller of `GlobalAlloc::alloc`.
        unsafe { System.alloc(layout) }
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        record_dealloc(layout.size());
        // SAFETY: forwarded verbatim from the caller of `GlobalAlloc::dealloc`.
        unsafe { System.dealloc(ptr, layout) }
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        record_alloc(layout.size(), false);
        // SAFETY: forwarded verbatim from the caller of `GlobalAlloc::alloc_zeroed`.
        unsafe { System.alloc_zeroed(layout) }
    }

    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        if new_size >= layout.size() {
            record_alloc(new_size - layout.size(), true);
        } else {
            let _ = ARMED.try_with(|armed| {
                if armed.get() {
                    let _ = REALLOC_COUNT.try_with(|c| c.set(c.get() + 1));
                }
            });
            record_dealloc(layout.size() - new_size);
        }
        // SAFETY: forwarded verbatim from the caller of `GlobalAlloc::realloc`.
        unsafe { System.realloc(ptr, layout, new_size) }
    }
}

#[global_allocator]
static GLOBAL: CountingAlloc = CountingAlloc;

fn measure<R>(f: impl FnOnce() -> R) -> (R, usize, usize) {
    let (result, allocs, reallocs, _peak) = measure_with_peak(f);
    (result, allocs, reallocs)
}

fn measure_with_peak<R>(f: impl FnOnce() -> R) -> (R, usize, usize, usize) {
    ALLOC_COUNT.with(|c| c.set(0));
    REALLOC_COUNT.with(|c| c.set(0));
    LIVE_BYTES.with(|c| c.set(0));
    PEAK_BYTES.with(|c| c.set(0));
    ARMED.with(|a| a.set(true));
    let result = f();
    ARMED.with(|a| a.set(false));
    let allocs = ALLOC_COUNT.with(Cell::get);
    let reallocs = REALLOC_COUNT.with(Cell::get);
    let peak = PEAK_BYTES.with(Cell::get);
    (result, allocs, reallocs, peak)
}

fn build_srt1_tree_value() -> Value {
    let mut entry_a = Map::new();
    entry_a.insert("mode", Value::from(0o100_644_u64));
    entry_a.insert("name", Value::from("lib.rs"));
    entry_a.insert("digest", Value::Bytes(vec![0x11; 32]));

    let mut entry_b = Map::new();
    entry_b.insert("mode", Value::from(0o100_755_u64));
    entry_b.insert("name", Value::from("build.rs"));
    entry_b.insert("digest", Value::Bytes(vec![0x22; 32]));

    let mut root = Map::new();
    root.insert("kind", Value::from("SRT1"));
    root.insert(
        "entries",
        Value::Array(vec![Value::Map(entry_a), Value::Map(entry_b)]),
    );
    Value::Map(root)
}

fn build_srp1_prolly_value() -> Value {
    let mut node = Map::new();
    node.insert("kind", Value::from("SRP1"));
    node.insert("level", Value::from(1_u64));
    node.insert(
        "keys",
        Value::Array(vec![
            Value::Bytes(vec![0x01; 16]),
            Value::Bytes(vec![0x02; 16]),
            Value::Bytes(vec![0x03; 16]),
        ]),
    );
    node.insert(
        "refs",
        Value::Array(vec![
            Value::Bytes(vec![0xaa; 32]),
            Value::Bytes(vec![0xbb; 32]),
            Value::Bytes(vec![0xcc; 32]),
        ]),
    );
    Value::Map(node)
}

fn build_state_cbor_value() -> Value {
    let mut env = Map::new();
    env.insert("CARGO_HOME", Value::from("/store/cargo"));
    env.insert("RUSTC", Value::from("/store/rust/bin/rustc"));

    let mut receipt = Map::new();
    receipt.insert("tool", Value::from("rust"));
    receipt.insert("version", Value::from("1.100.0"));
    receipt.insert("digest", Value::Bytes(vec![0x5a; 32]));

    let mut state = Map::new();
    state.insert("env", Value::Map(env));
    state.insert(
        "paths",
        Value::Array(vec![
            Value::from("/store/rust/bin"),
            Value::from("/store/nextest/bin"),
        ]),
    );
    state.insert("receipts", Value::Array(vec![Value::Map(receipt)]));
    Value::Map(state)
}

fn assert_encoded_len_zero_alloc_and_encode_single_alloc() {
    for value in [
        build_srt1_tree_value(),
        build_srp1_prolly_value(),
        build_state_cbor_value(),
    ] {
        let (measured, allocs, reallocs) = measure(|| encoded_len(&value).unwrap());
        assert_eq!(allocs, 0);
        assert_eq!(reallocs, 0);

        let (bytes, enc_allocs, enc_reallocs) = measure(|| encode(&value).unwrap());
        assert_eq!(enc_allocs, 1);
        assert_eq!(enc_reallocs, 0);
        assert_eq!(bytes.len(), measured);
        assert_eq!(bytes.capacity(), measured);
        assert_eq!(decode(&bytes).unwrap(), value);
    }
}

fn assert_writer_and_reader_zero_alloc_on_srt1_srp1_and_state() {
    let srt1_expected = encode(&build_srt1_tree_value()).unwrap();
    let srp1_expected = encode(&build_srp1_prolly_value()).unwrap();
    let state_expected = encode(&build_state_cbor_value()).unwrap();

    let mut srt1_buf = Vec::with_capacity(srt1_expected.len());
    let ((), allocs, reallocs) = measure(|| {
        let mut w = Writer::new(&mut srt1_buf);
        w.write_map(2, |m| {
            m.write_entry("kind", |vw| vw.write_str("SRT1"))?;
            m.write_entry("entries", |vw| {
                vw.write_array(2, |a| {
                    a.write_map(3, |em| {
                        em.write_entry("mode", |ev| ev.write_u64(0o100_644))?;
                        em.write_entry("name", |ev| ev.write_str("lib.rs"))?;
                        em.write_entry("digest", |ev| ev.write_bytes(&[0x11; 32]))
                    })?;
                    a.write_map(3, |em| {
                        em.write_entry("mode", |ev| ev.write_u64(0o100_755))?;
                        em.write_entry("name", |ev| ev.write_str("build.rs"))?;
                        em.write_entry("digest", |ev| ev.write_bytes(&[0x22; 32]))
                    })
                })
            })
        })
        .unwrap();
        w.finish().unwrap();
    });
    assert_eq!((allocs, reallocs), (0, 0));
    assert_eq!(srt1_buf, srt1_expected);

    let ((), allocs, reallocs) = measure(|| {
        let mut r = Reader::new(&srt1_buf);
        let mut m = r.read_map().unwrap();
        let (mk0, mv0) = m.next_entry().unwrap().unwrap();
        assert_eq!(mk0, "kind");
        assert_eq!(mv0.read_str().unwrap(), "SRT1");
        let (mk1, mv1) = m.next_entry().unwrap().unwrap();
        assert_eq!(mk1, "entries");
        let mut arr = mv1.read_array().unwrap();
        for expected_name in ["lib.rs", "build.rs"] {
            let mut em = arr.item().unwrap().read_map().unwrap();
            let (k0, v0) = em.next_entry().unwrap().unwrap();
            assert_eq!(k0, "mode");
            let _ = v0.read_u64().unwrap();
            let (k1, v1) = em.next_entry().unwrap().unwrap();
            assert_eq!(k1, "name");
            assert_eq!(v1.read_str().unwrap(), expected_name);
            let (k2, v2) = em.next_entry().unwrap().unwrap();
            assert_eq!(k2, "digest");
            assert_eq!(v2.read_bytes().unwrap().len(), 32);
            em.finish().unwrap();
        }
        arr.finish().unwrap();
        m.finish().unwrap();
        r.finish().unwrap();
    });
    assert_eq!((allocs, reallocs), (0, 0));

    let mut srp1_buf = Vec::with_capacity(srp1_expected.len());
    let ((), allocs, reallocs) = measure(|| {
        let mut w = Writer::new(&mut srp1_buf);
        w.write_map(4, |m| {
            m.write_entry("keys", |vw| {
                vw.write_array(3, |a| {
                    a.write_bytes(&[0x01; 16])?;
                    a.write_bytes(&[0x02; 16])?;
                    a.write_bytes(&[0x03; 16])
                })
            })?;
            m.write_entry("kind", |vw| vw.write_str("SRP1"))?;
            m.write_entry("refs", |vw| {
                vw.write_array(3, |a| {
                    a.write_bytes(&[0xaa; 32])?;
                    a.write_bytes(&[0xbb; 32])?;
                    a.write_bytes(&[0xcc; 32])
                })
            })?;
            m.write_entry("level", |vw| vw.write_u64(1))
        })
        .unwrap();
        w.finish().unwrap();
    });
    assert_eq!((allocs, reallocs), (0, 0));
    assert_eq!(srp1_buf, srp1_expected);

    let (raw_srp1, allocs, reallocs) = measure(|| {
        let mut r = Reader::new(&srp1_buf);
        let raw = r.read_raw().unwrap();
        r.finish().unwrap();
        raw
    });
    assert_eq!((allocs, reallocs), (0, 0));
    assert_eq!(raw_srp1, srp1_buf.as_slice());

    let mut state_buf = Vec::with_capacity(state_expected.len());
    let ((), allocs, reallocs) = measure(|| {
        let mut w = Writer::new(&mut state_buf);
        w.write_raw(&state_expected).unwrap();
        w.finish().unwrap();
    });
    assert_eq!((allocs, reallocs), (0, 0));
    assert_eq!(state_buf, state_expected);

    let ((), allocs, reallocs) = measure(|| {
        let mut r = Reader::new(&state_buf);
        let mut m = r.read_map().unwrap();
        let (sk0, sv0) = m.next_entry().unwrap().unwrap();
        assert_eq!(sk0, "env");
        sv0.skip().unwrap();
        let (sk1, sv1) = m.next_entry().unwrap().unwrap();
        assert_eq!(sk1, "paths");
        let mut paths = sv1.read_array().unwrap();
        assert_eq!(paths.item().unwrap().read_str().unwrap(), "/store/rust/bin");
        assert_eq!(
            paths.item().unwrap().read_str().unwrap(),
            "/store/nextest/bin"
        );
        paths.finish().unwrap();
        let (sk2, sv2) = m.next_entry().unwrap().unwrap();
        assert_eq!(sk2, "receipts");
        sv2.skip().unwrap();
        m.finish().unwrap();
        r.finish().unwrap();
    });
    assert_eq!((allocs, reallocs), (0, 0));
}

#[test]
fn zero_alloc_streaming_and_exact_preallocation() {
    assert_encoded_len_zero_alloc_and_encode_single_alloc();
    assert_writer_and_reader_zero_alloc_on_srt1_srp1_and_state();
    assert_new_fast_paths_zero_alloc();
    assert_hostile_nested_containers_strict_linear_memory();
    assert_value_move_extractors_zero_alloc_and_preserve_pointers();
}

fn assert_hostile_nested_containers_strict_linear_memory() {
    // 1. 1 MiB nested-array bomb (`Array(1_000_000)` repeated 200,000 times):
    // must fail immediately at the first oversized header with 0 heap allocations.
    let mut array_bomb = Vec::with_capacity(1_000_000);
    for _ in 0..200_000 {
        array_bomb.extend_from_slice(&[0x9a, 0x00, 0x0f, 0x42, 0x40]);
    }
    let (res, allocs, reallocs, peak) = measure_with_peak(|| decode(&array_bomb));
    assert_eq!(res.unwrap_err().code(), "truncated");
    assert_eq!((allocs, reallocs, peak), (0, 0, 0));

    let (w_res, w_allocs, _, w_peak) = measure_with_peak(|| WalkReader::new(&array_bomb).next());
    assert_eq!(w_res.unwrap().unwrap_err().code(), "truncated");
    assert_eq!((w_allocs, w_peak), (0, 0));

    let (r_res, r_allocs, _, r_peak) = measure_with_peak(|| Reader::new(&array_bomb).skip());
    assert_eq!(r_res.unwrap_err().code(), "truncated");
    assert_eq!((r_allocs, r_peak), (0, 0));

    // 2. Two-level overshoot bomb: outer Array(600_000), inner Array(600_000) in 1 MiB:
    // outer fits remaining bytes, inner must be refused before allocating inner Vec.
    let mut two_level_bomb = vec![0_u8; 1_000_000];
    two_level_bomb[0..5].copy_from_slice(&[0x9a, 0x00, 0x09, 0x27, 0xc0]);
    two_level_bomb[5..10].copy_from_slice(&[0x9a, 0x00, 0x09, 0x27, 0xc0]);
    let (res2, _allocs2, _reallocs2, peak2) = measure_with_peak(|| decode(&two_level_bomb));
    assert_eq!(res2.unwrap_err().code(), "truncated");
    assert!(
        peak2 <= 40 * two_level_bomb.len(),
        "two-level bomb peak {peak2} exceeded linear bound"
    );

    // 3. Adaptive 256-level nested array bomb in 64 KiB where every header stays below
    // unclaimed remaining bytes (`256 * 249 < 65_536`), truncated at EOF:
    // peak memory across all 256 open Vec<Value>s + stack must remain O(input.len()).
    let mut adaptive_arr = Vec::with_capacity(65_536);
    for _ in 0..256 {
        adaptive_arr.extend_from_slice(&[0x98, 250]);
    }
    adaptive_arr.resize(65_536, 0x80);
    // Replace tail so it truncates rather than completing or trailing.
    adaptive_arr.truncate(64_000);
    let (res3, _allocs3, _reallocs3, peak3) = measure_with_peak(|| decode(&adaptive_arr));
    assert_eq!(res3.unwrap_err().code(), "truncated");
    let max_linear_arr_bytes = 64 * adaptive_arr.len();
    assert!(
        peak3 <= max_linear_arr_bytes,
        "adaptive nested-array peak {peak3} exceeded linear budget {max_linear_arr_bytes}"
    );

    // 4. Adaptive 200-level nested map bomb in 64 KiB (`200 * 150 * 2 < 65_536`):
    // peak memory across all open Map entries + DecodeFrames must remain O(input.len()).
    let mut adaptive_map = Vec::with_capacity(65_536);
    for _ in 0..200 {
        adaptive_map.extend_from_slice(&[0xb8, 150, 0x61, b'a']);
    }
    adaptive_map.resize(62_000, 0x00);
    let (res4, _allocs4, _reallocs4, peak4) = measure_with_peak(|| decode(&adaptive_map));
    assert!(res4.is_err());
    let max_linear_map_bytes = 96 * adaptive_map.len();
    assert!(
        peak4 <= max_linear_map_bytes,
        "adaptive nested-map peak {peak4} exceeded linear budget {max_linear_map_bytes}"
    );

    // 5. WalkReader at exact SMALL_DEPTH (16) allocates 0 heap bytes.
    let mut depth16 = vec![0x81; 16];
    depth16.push(0x01);
    let (tok_count, allocs16, reallocs16, peak16) = measure_with_peak(|| {
        let mut n = 0_usize;
        for tok in WalkReader::new(&depth16) {
            let _ = tok.unwrap();
            n += 1;
        }
        n
    });
    assert_eq!(tok_count, 17);
    assert_eq!((allocs16, reallocs16, peak16), (0, 0, 0));
}

fn assert_value_move_extractors_zero_alloc_and_preserve_pointers() {
    let raw_bytes = vec![0xde, 0xad, 0xbe, 0xef];
    let bytes_ptr = raw_bytes.as_ptr();
    let v_bytes = Value::Bytes(raw_bytes);
    let (moved_bytes, allocs, reallocs) = measure(|| v_bytes.into_bytes().unwrap());
    assert_eq!((allocs, reallocs), (0, 0));
    assert_eq!(moved_bytes.as_ptr(), bytes_ptr);

    let raw_text = String::from("zero-copy-move");
    let text_ptr = raw_text.as_ptr();
    let v_text = Value::Text(raw_text);
    let (moved_text, allocs, reallocs) = measure(|| v_text.into_text().unwrap());
    assert_eq!((allocs, reallocs), (0, 0));
    assert_eq!(moved_text.as_ptr(), text_ptr);

    let raw_arr = vec![Value::Int(1), Value::Int(2)];
    let arr_ptr = raw_arr.as_ptr();
    let v_arr = Value::Array(raw_arr);
    let (moved_arr, allocs, reallocs) = measure(|| v_arr.into_array().unwrap());
    assert_eq!((allocs, reallocs), (0, 0));
    assert_eq!(moved_arr.as_ptr(), arr_ptr);

    let mut raw_map = Map::new();
    raw_map.insert("k", Value::Int(9));
    let entries_ptr = raw_map.as_slice().as_ptr();
    let v_map = Value::Map(raw_map);
    let (moved_entries, allocs, reallocs) = measure(|| v_map.into_map().unwrap().into_entries());
    assert_eq!((allocs, reallocs), (0, 0));
    assert_eq!(moved_entries.as_ptr(), entries_ptr);
}

fn assert_new_fast_paths_zero_alloc() {
    let srt1 = build_srt1_tree_value();
    let srt1_expected = encode(&srt1).unwrap();
    let srp1_expected = encode(&build_srp1_prolly_value()).unwrap();
    let state_expected = encode(&build_state_cbor_value()).unwrap();

    // WalkReader across SRT1, SRP1, and state.cbor performs 0 heap allocations.
    for buf in [
        srt1_expected.as_slice(),
        srp1_expected.as_slice(),
        state_expected.as_slice(),
    ] {
        let (count, allocs, reallocs) = measure(|| {
            let mut w = WalkReader::new(buf);
            let mut n = 0_usize;
            while let Some(tok) = w.next_token().unwrap() {
                if matches!(tok, Token::MapKey(_)) {
                    n += 1;
                }
            }
            n
        });
        assert!(count > 0);
        assert_eq!((allocs, reallocs), (0, 0));
    }

    // Writer::new_slice + MapWriter typed helpers perform 0 heap allocations.
    let mut stack_buf = [0_u8; 256];
    let (written, allocs, reallocs) = measure(|| {
        let mut w = Writer::new_slice(&mut stack_buf);
        w.write_map(2, |m| {
            m.write_str("kind", "SRT1")?;
            m.write_array("entries", 2, |a| {
                a.write_map(3, |em| {
                    em.write_u64("mode", 0o100_644)?;
                    em.write_str("name", "lib.rs")?;
                    em.write_bytes("digest", &[0x11; 32])
                })?;
                a.write_map(3, |em| {
                    em.write_u64("mode", 0o100_755)?;
                    em.write_str("name", "build.rs")?;
                    em.write_bytes("digest", &[0x22; 32])
                })
            })
        })
        .unwrap();
        w.finish().unwrap()
    });
    assert_eq!((allocs, reallocs), (0, 0));
    assert_eq!(&stack_buf[..written], srt1_expected.as_slice());

    // encode_into_slice performs 0 heap allocations.
    let mut enc_buf = [0_u8; 256];
    let (enc_len, allocs, reallocs) = measure(|| encode_into_slice(&srt1, &mut enc_buf).unwrap());
    assert_eq!((allocs, reallocs), (0, 0));
    assert_eq!(&enc_buf[..enc_len], srt1_expected.as_slice());

    // Value::eq on depth <= 16 trees and arrays performs 0 heap allocations.
    let srt1_clone = srt1.clone();
    let arr_a = Value::Array(vec![Value::Int(1), Value::Int(2), Value::Int(3)]);
    let arr_b = Value::Array(vec![Value::Int(1), Value::Int(9), Value::Int(3)]);
    let ((eq_same, eq_diff), allocs, reallocs) = measure(|| (srt1 == srt1_clone, arr_a == arr_b));
    assert!(eq_same);
    assert!(!eq_diff);
    assert_eq!((allocs, reallocs), (0, 0));

    // Dropping a flat Value::Map performs 0 heap allocations.
    let mut flat = Map::new();
    flat.insert("a", Value::Int(1));
    flat.insert("b", Value::Int(2));
    flat.insert("c", Value::Bool(true));
    let flat_val = Value::Map(flat);
    let ((), allocs, reallocs) = measure(|| drop(flat_val));
    assert_eq!((allocs, reallocs), (0, 0));

    // ConstWriter performs 0 heap allocations.
    let (cw_out, allocs, reallocs) = measure(|| {
        ConstWriter::<64>::new()
            .begin_map(2)
            .key("kind")
            .str("SRT1")
            .key("count")
            .u64(2)
            .finish()
    });
    assert_eq!((allocs, reallocs), (0, 0));
    assert_eq!(cw_out.1, 18);
}
