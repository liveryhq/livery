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
}

#[expect(unsafe_code)]
// SAFETY: delegates every allocation call directly to `std::alloc::System` with the
// caller's unchanged pointer and layout invariants, updating only thread-local `Cell`s.
unsafe impl GlobalAlloc for CountingAlloc {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        let _ = ARMED.try_with(|armed| {
            if armed.get() {
                let _ = ALLOC_COUNT.try_with(|c| c.set(c.get() + 1));
            }
        });
        // SAFETY: forwarded verbatim from the caller of `GlobalAlloc::alloc`.
        unsafe { System.alloc(layout) }
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        // SAFETY: forwarded verbatim from the caller of `GlobalAlloc::dealloc`.
        unsafe { System.dealloc(ptr, layout) }
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        let _ = ARMED.try_with(|armed| {
            if armed.get() {
                let _ = ALLOC_COUNT.try_with(|c| c.set(c.get() + 1));
            }
        });
        // SAFETY: forwarded verbatim from the caller of `GlobalAlloc::alloc_zeroed`.
        unsafe { System.alloc_zeroed(layout) }
    }

    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        let _ = ARMED.try_with(|armed| {
            if armed.get() {
                let _ = REALLOC_COUNT.try_with(|c| c.set(c.get() + 1));
            }
        });
        // SAFETY: forwarded verbatim from the caller of `GlobalAlloc::realloc`.
        unsafe { System.realloc(ptr, layout, new_size) }
    }
}

#[global_allocator]
static GLOBAL: CountingAlloc = CountingAlloc;

fn measure<R>(f: impl FnOnce() -> R) -> (R, usize, usize) {
    ALLOC_COUNT.with(|c| c.set(0));
    REALLOC_COUNT.with(|c| c.set(0));
    ARMED.with(|a| a.set(true));
    let result = f();
    ARMED.with(|a| a.set(false));
    let allocs = ALLOC_COUNT.with(Cell::get);
    let reallocs = REALLOC_COUNT.with(Cell::get);
    (result, allocs, reallocs)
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
        assert_eq!(m.next_key_str().unwrap(), Some("kind"));
        assert_eq!(m.value_reader().unwrap().read_str().unwrap(), "SRT1");
        assert_eq!(m.next_key_str().unwrap(), Some("entries"));
        let mut arr = m.value_reader().unwrap().read_array().unwrap();
        for expected_name in ["lib.rs", "build.rs"] {
            let mut em = arr.read_map().unwrap();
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
        let raw = r.read_raw_item().unwrap();
        r.finish().unwrap();
        raw
    });
    assert_eq!((allocs, reallocs), (0, 0));
    assert_eq!(raw_srp1, srp1_buf.as_slice());

    let mut state_buf = Vec::with_capacity(state_expected.len());
    let ((), allocs, reallocs) = measure(|| {
        let mut w = Writer::new(&mut state_buf);
        w.write_raw_item(&state_expected).unwrap();
        w.finish().unwrap();
    });
    assert_eq!((allocs, reallocs), (0, 0));
    assert_eq!(state_buf, state_expected);

    let ((), allocs, reallocs) = measure(|| {
        let mut r = Reader::new(&state_buf);
        let mut m = r.read_map().unwrap();
        assert_eq!(m.next_key_str().unwrap(), Some("env"));
        m.value_reader().unwrap().skip_item().unwrap();
        assert_eq!(m.next_key_str().unwrap(), Some("paths"));
        let mut paths = m.value_reader().unwrap().read_array().unwrap();
        assert_eq!(paths.read_str().unwrap(), "/store/rust/bin");
        assert_eq!(paths.read_str().unwrap(), "/store/nextest/bin");
        paths.finish().unwrap();
        assert_eq!(m.next_key_str().unwrap(), Some("receipts"));
        m.value_reader().unwrap().skip_item().unwrap();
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
        w.finish_len().unwrap()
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
