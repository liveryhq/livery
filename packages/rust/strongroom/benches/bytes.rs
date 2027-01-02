//! Hashing, chunking and compression: work on bytes in memory, without a store.

use std::hint::black_box;

use criterion::{BenchmarkId, Criterion, Throughput, criterion_group, criterion_main};
use livery_strongroom::internals::{
    FastCdcStream, build_bao_outboard, compress_default_bypass, compress_zstd, compress_zstd_dict,
    crc32c, decompress_zstd, decompress_zstd_dict, fastcdc_chunks, train_dictionary,
};
use livery_strongroom::{Algorithm, digest_of, digest_stream};

mod support;
use support::{KIB, MIB, quick, random, text};

fn hashing(c: &mut Criterion) {
    let mut group = c.benchmark_group("hash");
    for size in [100, 64 * KIB, 16 * MIB] {
        let data = random(size, 1);
        group.throughput(Throughput::Bytes(size as u64));
        for (name, algorithm) in [("sha256", Algorithm::Sha256), ("blake3", Algorithm::Blake3)] {
            group.bench_with_input(BenchmarkId::new(name, size), &data, |b, data| {
                b.iter(|| digest_of(data, algorithm).unwrap());
            });
        }
    }
    let data = random(16 * MIB, 1);
    group.bench_function("sha256-stream/16777216", |b| {
        b.iter(|| digest_stream(data.as_slice(), Algorithm::Sha256).unwrap());
    });
    group.bench_function("blake3-with-parts/16777216", |b| {
        b.iter(|| build_bao_outboard(&data));
    });
    group.bench_function("crc32c/16777216", |b| b.iter(|| crc32c(black_box(&data))));
    group.finish();
}

fn chunking(c: &mut Criterion) {
    let mut group = c.benchmark_group("chunk");
    let (least, usual, most) = (256 * KIB, MIB, 4 * MIB);
    group.throughput(Throughput::Bytes(16 * MIB as u64));
    for (kind, data) in [
        ("random", random(16 * MIB, 1)),
        ("text", text(16 * MIB, 1)),
        ("zeros", vec![0; 16 * MIB]),
    ] {
        group.bench_function(BenchmarkId::new("fastcdc", kind), |b| {
            b.iter(|| fastcdc_chunks(&data, least, usual, most).unwrap());
        });
    }
    let data = random(16 * MIB, 1);
    group.bench_function("fastcdc-stream/random", |b| {
        b.iter(|| {
            FastCdcStream::new(data.as_slice(), least, usual, most, 64 * KIB)
                .unwrap()
                .map(|chunk| chunk.unwrap().len())
                .sum::<usize>()
        });
    });
    group.finish();
}

fn compression(c: &mut Criterion) {
    let mut group = c.benchmark_group("compress");
    for size in [KIB, 64 * KIB, 4 * MIB] {
        group.throughput(Throughput::Bytes(size as u64));
        let (words, noise) = (text(size, 1), random(size, 1));
        group.bench_function(BenchmarkId::new("text", size), |b| {
            b.iter(|| compress_default_bypass(&words).unwrap());
        });
        group.bench_function(BenchmarkId::new("random", size), |b| {
            b.iter(|| compress_default_bypass(&noise).unwrap());
        });
        let small = compress_zstd(&words, 3).unwrap();
        group.bench_function(BenchmarkId::new("decompress-text", size), |b| {
            b.iter(|| decompress_zstd(&small).unwrap());
        });
    }
    let samples: Vec<Vec<u8>> = (0..500).map(|seed| text(KIB, seed)).collect();
    let dictionary = train_dictionary(&samples, 8 * KIB).unwrap();
    group.throughput(Throughput::Bytes(KIB as u64));
    group.bench_function("text-with-dictionary/1024", |b| {
        b.iter(|| compress_zstd_dict(&samples[7], &dictionary, 3).unwrap());
    });
    let small = compress_zstd_dict(&samples[7], &dictionary, 3).unwrap();
    group.bench_function("decompress-text-with-dictionary/1024", |b| {
        b.iter(|| decompress_zstd_dict(&small, &dictionary).unwrap());
    });
    group.finish();
}

criterion_group! {
    name = benches;
    config = quick();
    targets = hashing, chunking, compression
}
criterion_main!(benches);
