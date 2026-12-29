import assert from "node:assert/strict";
import test from "node:test";

import {
  StrongroomClient,
  decodeCbor,
  decodePackEntry,
  decodePointerEnvelope,
  lookupPackIndex,
  parsePackIndex,
} from "../src/lib/strongroom.ts";

const CORE_HEX =
  "5c7d31e8ec75ce5f8a1ccb1d7ea19712e0ae38f5200c110b58fc926caa02cf11";
const TREE_HEX =
  "03fec49e58b719ba9ffdda8ba119a581888ae3fbf736097c5782d824105870f7";

const PACK_B64 =
  "U1JQQUNLAAEAAAAAAAAAAgAAAAAAAAAAAAAANAAAAAAAAAA0omR0b29somRraW5kZHB5cGlkbmFtZWRydWZmaHZlcnNpb25zgaFndmVyc2lvbmUxLjAuMAEAAAAAAAAAAAAAPAAAAAAAAAA8hERTUlQxARg0gYQAa29ic2VydmF0aW9uGDRYIFx9Mejsdc5fihzLHX6hlxLgrjj1IAwRC1j8kmyqAs8R9N534l3b9mWDOUHb6HYswnbbEQZ/ICBPjDwFFOC/s7A=";
const IDX_B64 =
  "U1JQSURYAAEAAAAAAAAAAvTed+Jd2/ZlgzlB2+h2LMJ22xEGfyAgT4w8BRTgv7OwAAAAAAAAAAAAAAAAAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgAAAAIAAAACAAAAAgP+xJ5Ytxm6n/3ai6EZpYGIiuP79zYJfFeC2CQQWHD3XH0x6Ox1zl+KHMsdfqGXEuCuOPUgDBELWPySbKoCzxEAAAAAAAAAWAAAAAAAAAA8FTXtkAAAAAAAAAAAAAAAEAAAAAAAAAA0vEsNhwAAAAC3w4rro1dopklJ+k5qr0YRJamBQV4iJgtSqkyrhaeaKA==";
const LISTING_B64 =
  "o2Vsb29zZYBlcGFja3OBeEVmNGRlNzdlMjVkZGJmNjY1ODMzOTQxZGJlODc2MmNjMjc2ZGIxMTA2N2YyMDIwNGY4YzNjMDUxNGUwYmZiM2IwLnBhY2toc3RvcmVfaWRQxoBwnPkVLLLAoPzkLFhaDQ==";

function fromBase64(b64) {
  return new Uint8Array(Buffer.from(b64, "base64"));
}

function hexToBytes(hex) {
  return new Uint8Array(Buffer.from(hex, "hex"));
}

test("decodePointerEnvelope decodes [payload_bytes, signatures] and formats bstr(32) digests", () => {
  const coreBytes = hexToBytes(CORE_HEX);
  const recBytes = hexToBytes(TREE_HEX);
  const sigBytes = new Uint8Array(64).fill(0xab);

  function encBytes(b) {
    if (b.length < 24) return [0x40 | b.length, ...b];
    return [0x58, b.length, ...b];
  }
  function encText(s) {
    const b = new TextEncoder().encode(s);
    if (b.length < 24) return [0x60 | b.length, ...b];
    return [0x78, b.length, ...b];
  }
  const toolEntry = [
    0xa2,
    ...encText("core"), ...encBytes(coreBytes),
    ...encText("record"), ...encBytes(recBytes),
  ];
  const toolsMap = [0xa1, ...encText("ruff"), ...toolEntry];
  const payload = new Uint8Array([
    0xa6,
    ...encText("role"), ...encText("pointer"),
    ...encText("tools"), ...toolsMap,
    ...encText("schema"), 0x01,
    ...encText("expires"), ...encText("2030-01-01T00:00:00Z"),
    ...encText("version"), 0x03,
    ...encText("algorithm"), ...encText("sha256"),
  ]);
  const sigEntry = [
    0xa3,
    ...encText("alg"), ...encText("ed25519"),
    ...encText("sig"), ...encBytes(sigBytes),
    ...encText("keyid"), ...encText("sha256:test"),
  ];
  const envelope = new Uint8Array([0x82, ...encBytes(payload), 0x81, ...sigEntry]);
  const doc = decodePointerEnvelope(envelope);
  assert.equal(doc.schema, 1);
  assert.equal(doc.role, "pointer");
  assert.equal(doc.version, 3);
  assert.equal(doc.expires, "2030-01-01T00:00:00Z");
  assert.equal(doc.algorithm, "sha256");
  assert.deepEqual(doc.tools, {
    ruff: { core: `sha256:${CORE_HEX}`, record: `sha256:${TREE_HEX}` },
  });
  assert.equal(doc.signatures?.length, 1);
  assert.equal(doc.signatures?.[0].alg, "ed25519");
  assert.equal(doc.signatures?.[0].sig, "ab".repeat(64));
  assert.throws(() => decodePointerEnvelope(new Uint8Array([0xa0])), /2-element/);
});

test("decodes Python-generated v2 listing, idx, core CBOR blob, and SRT1 tree", () => {
  const listingBytes = fromBase64(LISTING_B64);
  const listing = decodeCbor(listingBytes);
  assert.equal(Array.isArray(listing.loose), true);
  assert.equal(listing.loose.length, 0);
  assert.equal(listing.packs.length, 1);
  const packName = listing.packs[0];
  assert.match(packName, /^[0-9a-f]{64}\.pack$/);

  const packBytes = fromBase64(PACK_B64);
  const idxBytes = fromBase64(IDX_B64);
  const idx = parsePackIndex(`objects/pack/${packName}`, idxBytes);
  assert.equal(idx.count, 2);

  const coreHit = lookupPackIndex(idx, hexToBytes(CORE_HEX));
  assert.ok(coreHit !== null);
  assert.equal(coreHit.encoding, 0);
  const coreEnd =
    coreHit.endOffset !== null ? coreHit.endOffset : packBytes.length;
  const corePayload = decodePackEntry(packBytes.subarray(coreHit.offset, coreEnd));
  assert.deepEqual(decodeCbor(corePayload), {
    tool: { name: "ruff", kind: "pypi" },
    versions: [{ version: "1.0.0" }],
  });

  const treeHit = lookupPackIndex(idx, hexToBytes(TREE_HEX));
  assert.ok(treeHit !== null);
  const treeEnd =
    treeHit.endOffset !== null ? treeHit.endOffset : packBytes.length;
  const treePayload = decodePackEntry(packBytes.subarray(treeHit.offset, treeEnd));
  const rawTree = decodeCbor(treePayload);
  assert.equal(Array.isArray(rawTree), true);
  assert.equal(rawTree.length, 4);
  assert.deepEqual(Array.from(rawTree[0]), [0x53, 0x52, 0x54, 0x31]);
});

test("StrongroomClient resolves packed objects over HTTP Range and normalizes SRT1 trees", async () => {
  const listingBytes = fromBase64(LISTING_B64);
  const listing = decodeCbor(listingBytes);
  const packName = listing.packs[0];
  const idxName = packName.replace(/\.pack$/, ".idx");
  const packBytes = fromBase64(PACK_B64);
  const idxBytes = fromBase64(IDX_B64);

  const rangeRequests = [];
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    const u = String(url);
    if (u === "/listing.cbor") {
      return new Response(listingBytes, { status: 200 });
    }
    if (u === `/objects/pack/${idxName}`) {
      return new Response(idxBytes, { status: 200 });
    }
    if (u === `/objects/pack/${packName}`) {
      const range = init?.headers?.Range ?? "";
      rangeRequests.push(range);
      const match = /^bytes=(\d+)-(\d+)$/.exec(range);
      assert.ok(match, `expected Range header, got ${range}`);
      const start = Number(match[1]);
      const end = Number(match[2]);
      return new Response(packBytes.subarray(start, end + 1), { status: 206 });
    }
    return new Response("not found", { status: 404 });
  };
  try {
    const client = new StrongroomClient();
    const core = await client.fetchObject(`sha256:${CORE_HEX}`);
    assert.deepEqual(core, {
      tool: { name: "ruff", kind: "pypi" },
      versions: [{ version: "1.0.0" }],
    });
    const tree = await client.fetchObject(`sha256:${TREE_HEX}`);
    assert.deepEqual(tree, {
      entries: [
        {
          name: "observation",
          kind: "blob",
          digest: `sha256:${CORE_HEX}`,
          size: 52,
          executable: false,
        },
      ],
    });
    assert.equal(rangeRequests.length, 2);
  } finally {
    globalThis.fetch = origFetch;
  }
});
