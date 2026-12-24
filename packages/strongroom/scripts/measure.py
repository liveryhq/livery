"""Reproducible corpus measurement harness for strongroom v2 policy tuning.

Not shipped in the wheel (`pyproject.toml` packages only `livery.strongroom`).
Measures packing thresholds, zstd dictionary sizes, incompressible bypass,
`SRR1` ZIP/wheel reconstruction, `ProllyMap` node targets, FastCDC chunk
sizes, and 1/4/16-thread `put_many`/`get_many` throughput and latency.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import random
import tempfile
import time
import zipfile
from collections.abc import Sequence
from pathlib import Path

from livery.strongroom._compact import compact
from livery.strongroom._formats._blake3 import compute_digest_bytes
from livery.strongroom._formats._chunkers import fastcdc_chunks
from livery.strongroom._formats._policy import StoragePolicy
from livery.strongroom._formats._prolly import SCHEMA_GENERIC
from livery.strongroom._formats._recipe import (
    ChunkSeg,
    LiteralSeg,
    Recipe,
)
from livery.strongroom._objects import ObjectEngine
from livery.strongroom._prolly_map import (
    apply_mutations,
    build_from_sorted,
)


def _dir_bytes(root: Path) -> int:
    total = 0
    for path in root.rglob("*"):
        if path.is_file():
            total += path.stat().st_size
    return total


def _make_tool_corpus(seed: int = 20261224) -> list[tuple[str, bytes]]:
    rng = random.Random(seed)
    files: list[tuple[str, bytes]] = []
    # Small repetitive metadata, headers, and Python stubs.
    for i in range(600):
        header = (
            f"# Generated tool descriptor {i}\n"
            f'name = "tool-{i % 40}"\n'
            f'version = "1.{i % 10}.{i % 5}"\n'
            'license = "MIT"\n'
            "dependencies = ['core>=1.0', 'runtime>=2.0', 'codec>=0.5']\n"
        )
        body = (f"export KEY_{i % 12}=value_{i % 7}\n" * 6).encode("utf-8")
        files.append((f"meta/tool_{i:04d}.toml", header.encode("utf-8") + body))
    # Medium text scripts (compressible).
    for i in range(80):
        text = (
            f"def entry_{i}(ctx: object) -> int:\n"
            "    total = 0\n"
            "    for idx in range(32):\n"
            "        total += idx * 3 + 7\n"
            "    return total\n"
        ) * 24
        files.append((f"lib/mod_{i:03d}.py", text.encode("utf-8")))
    # Incompressible pseudo-random binary payloads (>64 KiB and <64 KiB).
    for i in range(10):
        files.append((f"bin/small_{i:02d}.bin", rng.randbytes(32 * 1024)))
    for i in range(4):
        files.append((f"bin/large_{i:02d}.bin", rng.randbytes(96 * 1024)))
    return files


def _measure_tools_packing(
    corpus: Sequence[tuple[str, bytes]],
    *,
    thresholds: Sequence[int] = (16 * 1024, 64 * 1024, 256 * 1024),
    dict_sizes: Sequence[int] = (0, 16 * 1024, 32 * 1024),
) -> list[dict[str, object]]:
    raw_bytes = sum(len(data) for _, data in corpus)
    results: list[dict[str, object]] = []
    for threshold in thresholds:
        for dict_size in dict_sizes:
            with tempfile.TemporaryDirectory() as tmp:
                store_dir = Path(tmp) / "store"
                eng = ObjectEngine.create(
                    store_dir,
                    policy=StoragePolicy(
                        pack_threshold=threshold,
                        min_savings_pct=5,
                        zstd_level=3,
                    ),
                )
                t0 = time.perf_counter()
                digests = eng.put_many([(data, None) for _, data in corpus])
                eng.seal()
                write_s = time.perf_counter() - t0
                before_bytes = _dir_bytes(store_dir)
                packs_before = len(
                    list((store_dir / "objects" / "pack").glob("*.pack"))
                )
                if dict_size > 0:
                    compact(eng, train_dict=True, dict_size=dict_size)
                after_bytes = _dir_bytes(store_dir)
                packs_after = len(list((store_dir / "objects" / "pack").glob("*.pack")))
                t1 = time.perf_counter()
                _ = eng.get_many(digests)
                read_s = time.perf_counter() - t1
                eng.close()
                results.append(
                    {
                        "pack_threshold": threshold,
                        "dict_max_size": dict_size,
                        "raw_bytes": raw_bytes,
                        "before_compact_bytes": before_bytes,
                        "after_compact_bytes": after_bytes,
                        "ratio": round(after_bytes / raw_bytes, 4),
                        "packs_before": packs_before,
                        "packs_after": packs_after,
                        "write_ms": round(write_s * 1000, 2),
                        "read_ms": round(read_s * 1000, 2),
                    }
                )
    return results


def _build_wheel_bytes(version: str, shared_files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in sorted(shared_files.items()):
            zf.writestr(name, data)
        meta = f"Metadata-Version: 2.1\nName: demo\nVersion: {version}\n"
        zf.writestr(f"demo-{version}.dist-info/METADATA", meta.encode("utf-8"))
    return buf.getvalue()


def _measure_wheel_recipe_dedup() -> dict[str, object]:
    shared_payload = (
        "def compute(x: int) -> int:\n    return (x * 2654435761) & 0xFFFFFFFF\n" * 600
    ).encode("utf-8")
    shared = {f"demo/part_{i}.py": shared_payload + bytes([i]) for i in range(6)}
    v1 = _build_wheel_bytes("1.0.0", shared)
    v2 = _build_wheel_bytes("1.0.1", shared)
    with tempfile.TemporaryDirectory() as tmp:
        eng = ObjectEngine.create(Path(tmp) / "store")
        # Build byte-exact SRR1 recipes: shared file slices stored once,
        # ZIP headers/central directory stored inline as LiteralSeg framing.
        raw_total = len(v1) + len(v2)
        recipes: list[tuple[bytes, Recipe]] = []
        for wheel in (v1, v2):
            segs: list[LiteralSeg | ChunkSeg] = []
            cursor = 0
            for _name, payload in sorted(shared.items()):
                pos = wheel.index(payload, cursor)
                if pos > cursor:
                    segs.append(LiteralSeg(wheel[cursor:pos]))
                d = eng.put(payload)
                segs.append(ChunkSeg(d, len(payload)))
                cursor = pos + len(payload)
            if cursor < len(wheel):
                segs.append(LiteralSeg(wheel[cursor:]))
            rec = Recipe(total_size=len(wheel), segments=tuple(segs))
            rd = eng.put(rec.encode())
            recipes.append((rd, rec))
        eng.seal()
        stored_bytes = _dir_bytes(Path(tmp) / "store")
        # Verify exact byte-for-byte reconstruction and Range seek.
        for expected, (rd, rec) in zip((v1, v2), recipes, strict=True):
            rebuilt = bytearray()
            for seg in rec.segments:
                if isinstance(seg, LiteralSeg):
                    rebuilt.extend(seg.data)
                elif isinstance(seg, ChunkSeg):
                    rebuilt.extend(eng.get(seg.digest))
            assert bytes(rebuilt) == expected
            # Verify random-access middle slice via open_stream.
            mid = len(expected) // 2
            with eng.open_stream(rd) as stream:
                stream.seek(mid)
                assert stream.read(128) == expected[mid : mid + 128]
        eng.close()
    return {
        "raw_wheel_bytes": raw_total,
        "dedup_store_bytes": stored_bytes,
        "ratio": round(stored_bytes / raw_total, 4),
        "versions": 2,
    }


def _measure_prolly_and_fastcdc() -> dict[str, object]:
    # ProllyMap boundary-mask sweep over 10,000 entries (~32, ~64, ~128 fanout).
    prolly_results: list[dict[str, object]] = []
    entries = [
        (f"item/{i:06d}".encode("ascii"), f"val-{i % 100}") for i in range(10_000)
    ]
    for mask in (0x1F, 0x3F, 0x7F):

        class _MemStore:
            def __init__(self) -> None:
                self.blocks: dict[bytes, bytes] = {}

            def put_node(self, data: bytes) -> bytes:
                d = compute_digest_bytes(data, "sha256")
                self.blocks[d] = data
                return d

            def get_node(self, digest: bytes) -> bytes:
                return self.blocks[digest]

        store = _MemStore()
        blocks = store.blocks
        t0 = time.perf_counter()
        root = build_from_sorted(
            store,
            entries,
            schema_id=SCHEMA_GENERIC,
            mask=mask,
        )
        build_ms = (time.perf_counter() - t0) * 1000
        nodes_before = len(blocks)
        t1 = time.perf_counter()
        _ = apply_mutations(
            store,
            root,
            {b"item/005000": "updated"},
            mask=mask,
        )
        mut_ms = (time.perf_counter() - t1) * 1000
        prolly_results.append(
            {
                "boundary_mask": hex(mask),
                "expected_fanout": mask + 1,
                "entries": len(entries),
                "node_count": nodes_before,
                "single_key_new_nodes": len(blocks) - nodes_before,
                "build_ms": round(build_ms, 2),
                "single_mutation_ms": round(mut_ms, 3),
                "root_prefix": root.hex()[:12],
            }
        )

    # FastCDC average chunk size sweep on a 2 MiB deterministic buffer.
    rng = random.Random(42)
    blob = rng.randbytes(2 * 1024 * 1024)
    cdc_results: list[dict[str, object]] = []
    for min_sz, avg, max_sz in (
        (4 * 1024, 16 * 1024, 64 * 1024),
        (16 * 1024, 64 * 1024, 256 * 1024),
    ):
        t0 = time.perf_counter()
        chunks = fastcdc_chunks(blob, min_size=min_sz, avg_size=avg, max_size=max_sz)
        ms = (time.perf_counter() - t0) * 1000
        cdc_results.append(
            {
                "avg_size": avg,
                "chunk_count": len(chunks),
                "mean_chunk_bytes": round(len(blob) / len(chunks), 1),
                "elapsed_ms": round(ms, 2),
            }
        )
    return {"prolly": prolly_results, "fastcdc": cdc_results}


def _measure_threaded_throughput(
    *, threads_list: Sequence[int] = (1, 4, 16), obj_count: int = 2000
) -> list[dict[str, object]]:
    payloads = [
        f"payload-{i:06d}-".encode("ascii") + (b"x" * 240) for i in range(obj_count)
    ]
    results: list[dict[str, object]] = []
    for workers in threads_list:
        with tempfile.TemporaryDirectory() as tmp:
            eng = ObjectEngine.create(Path(tmp) / "store")
            chunk = max(1, obj_count // workers)
            batches = [
                [(p, None) for p in payloads[i : i + chunk]]
                for i in range(0, len(payloads), chunk)
            ]
            t0 = time.perf_counter()
            digests: list[bytes] = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                for batch_res in pool.map(eng.put_many, batches):
                    digests.extend(batch_res)
            eng.seal()
            put_s = time.perf_counter() - t0

            d_batches = [digests[i : i + chunk] for i in range(0, len(digests), chunk)]
            t1 = time.perf_counter()
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                got = sum(len(res) for res in pool.map(eng.get_many, d_batches))
            get_s = time.perf_counter() - t1
            assert got == len(digests)
            eng.close()
            results.append(
                {
                    "threads": workers,
                    "objects": obj_count,
                    "put_ms": round(put_s * 1000, 2),
                    "put_ops_per_s": round(obj_count / max(put_s, 1e-6), 1),
                    "get_ms": round(get_s * 1000, 2),
                    "get_ops_per_s": round(obj_count / max(get_s, 1e-6), 1),
                }
            )
    return results


def main(argv: Sequence[str] | None = None) -> int:
    """Run the corpus benchmark and write the JSON report to `--out`."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--corpus",
        choices=("tools", "all"),
        default="tools",
        help="Corpus profile to benchmark.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(".workshop/strongroom-measure.json"),
        help="Output JSON report path.",
    )
    args = parser.parse_args(argv)
    corpus = _make_tool_corpus()
    report: dict[str, object] = {
        "corpus": args.corpus,
        "tools_packing": _measure_tools_packing(corpus),
        "wheel_recipe_dedup": _measure_wheel_recipe_dedup(),
        "structures": _measure_prolly_and_fastcdc(),
        "concurrency": _measure_threaded_throughput(),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
