export interface PointerSignature {
  alg: string;
  keyid: string;
  sig: string;
}

export interface PointerToolEntry {
  core: string;
  record: string;
  surface?: string;
}

export interface PointerDocument {
  schema: number;
  role: string;
  version?: number;
  expires?: string;
  algorithm: string;
  tools: Record<string, PointerToolEntry>;
  signatures?: PointerSignature[];
}

export interface HostDeployment {
  url?: string;
  sha256?: string;
  entry_points?: string[];
  paths?: string[];
  root?: string;
  file?: string;
  format?: string;
  rename?: Record<string, string>;
  shims?: Record<string, string>;
  env?: Record<string, string>;
  exclude?: string[];
  libc?: string;
  min_glibc?: string;
}

export interface VersionEntry {
  version: string;
  date?: string;
  published_at?: string;
  yanked?: boolean | string;
  provenance?: Record<string, unknown>;
  hosts?: Record<string, HostDeployment>;
}

export interface ToolRecordMeta {
  name: string;
  kind: string;
  description?: string;
  hosts?: string[];
  min_version?: string;
  verify?: { method?: string };
  layout?: { entry_points?: string[] };
}

export interface CoreBlob {
  tool: ToolRecordMeta;
  versions: VersionEntry[];
}

export interface StrongroomTreeEntry {
  name: string;
  kind: "tree" | "blob";
  digest: string;
  size: number;
  executable?: boolean;
}

export interface StrongroomTree {
  entries: StrongroomTreeEntry[];
}

export interface ObservationBlob {
  date?: string;
  help?: string;
  platforms?: string[];
  extractor?: number;
  absent?: Record<string, Record<string, string[]>>;
}

export interface OptionSpec {
  flags?: string[];
  negation?: string;
  help?: string;
  type?: string;
  default?: unknown;
  choices?: string[];
  optional_value?: boolean;
}

export interface VerbSpec {
  help?: string;
  lead?: string;
  options?: Record<string, OptionSpec>;
}

export interface CatalogTool {
  name: string;
  description: string;
  kind: string;
  latest: string;
  latest_date: string;
  version_count: number;
  hosts: string[];
  entry_points: string[];
  verify: string;
  has_surface: boolean;
  verb_count: number;
  core: string;
  record: string;
  surface: string;
  hydrated?: boolean;
}

export interface CatalogDocument {
  schema: number;
  algorithm: string;
  tool_count: number;
  tools: CatalogTool[];
}

const TEXT_DECODER = new TextDecoder("utf-8", { fatal: true });
const IDX_MAGIC = [0x53, 0x52, 0x50, 0x49, 0x44, 0x58, 0x00, 0x01];
const DIGEST_SIZE = 32;
const FANOUT_SIZE = 256;
const IDX_HEADER_SIZE = 16;
const IDX_ROW_SIZE = 24;
const ENTRY_HEADER_SIZE = 20;

export function decodeCbor(input: Uint8Array): unknown {
  let pos = 0;

  function readArg(info: number): number {
    if (info < 24) return info;
    if (info === 24) {
      if (pos + 1 > input.length) throw new Error("truncated CBOR uint8");
      return input[pos++];
    }
    if (info === 25) {
      if (pos + 2 > input.length) throw new Error("truncated CBOR uint16");
      const val = (input[pos] << 8) | input[pos + 1];
      pos += 2;
      return val;
    }
    if (info === 26) {
      if (pos + 4 > input.length) throw new Error("truncated CBOR uint32");
      const view = new DataView(input.buffer, input.byteOffset + pos, 4);
      pos += 4;
      return view.getUint32(0, false);
    }
    if (info === 27) {
      if (pos + 8 > input.length) throw new Error("truncated CBOR uint64");
      const view = new DataView(input.buffer, input.byteOffset + pos, 8);
      pos += 8;
      const val = view.getBigUint64(0, false);
      if (val > BigInt(Number.MAX_SAFE_INTEGER)) {
        throw new Error("CBOR uint64 exceeds safe JS integer");
      }
      return Number(val);
    }
    throw new Error(`unsupported CBOR additional info ${info}`);
  }

  function decodeItem(): unknown {
    if (pos >= input.length) throw new Error("truncated CBOR item");
    const initial = input[pos++];
    const major = initial >> 5;
    const info = initial & 0x1f;
    if (major === 0) return readArg(info);
    if (major === 1) return -1 - readArg(info);
    if (major === 2) {
      const len = readArg(info);
      if (pos + len > input.length) throw new Error("truncated CBOR bytes");
      const out = input.slice(pos, pos + len);
      pos += len;
      return out;
    }
    if (major === 3) {
      const len = readArg(info);
      if (pos + len > input.length) throw new Error("truncated CBOR text");
      const out = TEXT_DECODER.decode(input.subarray(pos, pos + len));
      pos += len;
      return out;
    }
    if (major === 4) {
      const len = readArg(info);
      const arr: unknown[] = [];
      for (let i = 0; i < len; i++) arr.push(decodeItem());
      return arr;
    }
    if (major === 5) {
      const len = readArg(info);
      const map: Record<string, unknown> = {};
      for (let i = 0; i < len; i++) {
        const key = decodeItem();
        if (typeof key !== "string") throw new Error("CBOR map key must be text");
        map[key] = decodeItem();
      }
      return map;
    }
    if (major === 7) {
      if (info === 20) return false;
      if (info === 21) return true;
      if (info === 22) return null;
      throw new Error(`unsupported CBOR simple value ${info}`);
    }
    throw new Error(`unsupported CBOR major type ${major}`);
  }

  const value = decodeItem();
  if (pos !== input.length) throw new Error("trailing CBOR bytes");
  return value;
}

function bytesToHex(bytes: Uint8Array): string {
  let out = "";
  for (let i = 0; i < bytes.length; i++) {
    out += bytes[i].toString(16).padStart(2, "0");
  }
  return out;
}

function hexToBytes(hex: string): Uint8Array {
  if (hex.length !== DIGEST_SIZE * 2) {
    throw new Error(`invalid digest hex length: ${hex.length}`);
  }
  const out = new Uint8Array(DIGEST_SIZE);
  for (let i = 0; i < DIGEST_SIZE; i++) {
    out[i] = Number.parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  }
  return out;
}

function compareBytes(a: Uint8Array, b: Uint8Array): number {
  const n = Math.min(a.length, b.length);
  for (let i = 0; i < n; i++) {
    if (a[i] !== b[i]) return a[i] - b[i];
  }
  return a.length - b.length;
}

interface IdxTable {
  packKey: string;
  count: number;
  fanout: Uint32Array;
  digests: Uint8Array;
  offsets: Float64Array;
  plainSizes: Float64Array;
  encodings: Uint8Array;
  sortedOffsets: number[];
}

export function parsePackIndex(packKey: string, data: Uint8Array): IdxTable {
  const bodyLen = data.length - DIGEST_SIZE;
  if (bodyLen < IDX_HEADER_SIZE + DIGEST_SIZE + FANOUT_SIZE * 4) {
    throw new Error("truncated pack .idx");
  }
  for (let i = 0; i < IDX_MAGIC.length; i++) {
    if (data[i] !== IDX_MAGIC[i]) throw new Error("invalid pack .idx magic");
  }
  const view = new DataView(data.buffer, data.byteOffset, bodyLen);
  const count = view.getUint32(12, false);
  const fanoutBase = IDX_HEADER_SIZE + DIGEST_SIZE;
  const fanout = new Uint32Array(FANOUT_SIZE);
  for (let i = 0; i < FANOUT_SIZE; i++) {
    fanout[i] = view.getUint32(fanoutBase + i * 4, false);
  }
  const digestsBase = fanoutBase + FANOUT_SIZE * 4;
  const rowsBase = digestsBase + count * DIGEST_SIZE;
  const digests = data.slice(digestsBase, rowsBase);
  const offsets = new Float64Array(count);
  const plainSizes = new Float64Array(count);
  const encodings = new Uint8Array(count);
  const sortedOffsets: number[] = [];
  for (let i = 0; i < count; i++) {
    const off = Number(view.getBigUint64(rowsBase + i * IDX_ROW_SIZE, false));
    offsets[i] = off;
    plainSizes[i] = Number(view.getBigUint64(rowsBase + i * IDX_ROW_SIZE + 8, false));
    encodings[i] = data[rowsBase + i * IDX_ROW_SIZE + 20];
    sortedOffsets.push(off);
  }
  sortedOffsets.sort((a, b) => a - b);
  return { packKey, count, fanout, digests, offsets, plainSizes, encodings, sortedOffsets };
}

export function lookupPackIndex(
  idx: IdxTable,
  digest: Uint8Array,
): { offset: number; plainSize: number; encoding: number; endOffset: number | null } | null {
  const bucket = digest[0];
  let lo = bucket === 0 ? 0 : idx.fanout[bucket - 1];
  let hi = idx.fanout[bucket];
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    const cand = idx.digests.subarray(mid * DIGEST_SIZE, (mid + 1) * DIGEST_SIZE);
    const cmp = compareBytes(cand, digest);
    if (cmp === 0) {
      const offset = idx.offsets[mid];
      let endOffset: number | null = null;
      for (let i = 0; i < idx.sortedOffsets.length; i++) {
        if (idx.sortedOffsets[i] > offset) {
          endOffset = idx.sortedOffsets[i];
          break;
        }
      }
      return {
        offset,
        plainSize: idx.plainSizes[mid],
        encoding: idx.encodings[mid],
        endOffset,
      };
    }
    if (cmp < 0) lo = mid + 1;
    else hi = mid;
  }
  return null;
}

export function decodePackEntry(raw: Uint8Array): Uint8Array {
  if (raw.length < ENTRY_HEADER_SIZE) throw new Error("truncated pack entry");
  const view = new DataView(raw.buffer, raw.byteOffset, raw.byteLength);
  const encoding = raw[1];
  const hasRef = raw[3];
  const payloadLen = Number(view.getBigUint64(12, false));
  if (encoding !== 0) {
    throw new Error(`unsupported pack entry encoding ${encoding} in browser`);
  }
  const start = ENTRY_HEADER_SIZE + (hasRef ? DIGEST_SIZE : 0);
  if (raw.length < start + payloadLen) throw new Error("truncated pack entry payload");
  return raw.slice(start, start + payloadLen);
}

function normalizeSrt1Tree(decoded: unknown, algorithm: string): unknown {
  if (
    Array.isArray(decoded) &&
    decoded.length === 4 &&
    decoded[0] instanceof Uint8Array &&
    decoded[0].length === 4 &&
    decoded[0][0] === 0x53 &&
    decoded[0][1] === 0x52 &&
    decoded[0][2] === 0x54 &&
    decoded[0][3] === 0x31 &&
    Array.isArray(decoded[3])
  ) {
    const entries: StrongroomTreeEntry[] = [];
    for (const row of decoded[3]) {
      if (!Array.isArray(row) || row.length < 4) continue;
      const kind = row[0];
      const name = String(row[1]);
      if ((kind === 0 || kind === 1 || kind === 2 || kind === 5) && row[3] instanceof Uint8Array) {
        entries.push({
          name,
          kind: kind === 2 || kind === 5 ? "tree" : "blob",
          digest: `${algorithm}:${bytesToHex(row[3])}`,
          size: Number(row[2]),
          executable: kind === 1,
        });
      }
    }
    return { entries };
  }
  return decoded;
}

export function objectPath(digest: string): string {
  const idx = digest.indexOf(":");
  if (idx <= 0) {
    throw new Error(`Invalid digest: ${digest}`);
  }
  const alg = digest.slice(0, idx);
  const hex = digest.slice(idx + 1);
  return `objects/${alg}/${hex.slice(0, 2)}/${hex.slice(2)}`;
}

export function summaryFromCore(
  name: string,
  entry: PointerToolEntry,
  core: CoreBlob,
): CatalogTool {
  const tool = core.tool ?? { name, kind: "unknown" };
  const versions = core.versions ?? [];
  const latest = versions.length ? versions[versions.length - 1] : undefined;
  const latestHosts = latest?.hosts ? Object.keys(latest.hosts).sort() : [];
  const hosts = tool.hosts && tool.hosts.length ? [...tool.hosts] : latestHosts;

  const entryPoints: string[] = [];
  if (Array.isArray(tool.layout?.entry_points)) {
    entryPoints.push(...tool.layout.entry_points);
  }
  if (!entryPoints.length && latest?.hosts) {
    for (const dep of Object.values(latest.hosts)) {
      if (Array.isArray(dep.entry_points)) {
        for (const ep of dep.entry_points) {
          if (!entryPoints.includes(ep)) entryPoints.push(ep);
        }
      }
    }
  }

  let verify = tool.verify?.method ?? "";
  if (!verify) {
    if (tool.kind === "download") verify = "sha256";
    else if (tool.kind === "pypi" || tool.kind === "npm" || tool.kind === "dotnet") {
      verify = `delegated:${tool.kind}`;
    } else {
      verify = tool.kind || "unknown";
    }
  }

  return {
    name,
    description: (tool.description ?? "").trim(),
    kind: tool.kind || "unknown",
    latest: latest?.version ?? "",
    latest_date: latest?.published_at ?? latest?.date ?? "",
    version_count: versions.length,
    hosts,
    entry_points: entryPoints.slice(0, 6),
    verify,
    has_surface: Boolean(entry.surface),
    verb_count: 0,
    core: entry.core,
    record: entry.record,
    surface: entry.surface ?? "",
    hydrated: true,
  };
}

export function stubFromPointer(name: string, entry: PointerToolEntry): CatalogTool {
  return {
    name,
    description: "",
    kind: "loading",
    latest: "",
    latest_date: "",
    version_count: 0,
    hosts: [],
    entry_points: [],
    verify: "",
    has_surface: Boolean(entry.surface),
    verb_count: 0,
    core: entry.core,
    record: entry.record,
    surface: entry.surface ?? "",
    hydrated: false,
  };
}

export function decodePointerEnvelope(input: Uint8Array): PointerDocument {
  const outer = decodeCbor(input);
  if (!Array.isArray(outer) || outer.length !== 2) {
    throw new Error("pointer.cbor must be a 2-element CBOR array");
  }
  const [payloadBytes, rawSigs] = outer;
  if (!(payloadBytes instanceof Uint8Array)) {
    throw new Error("pointer.cbor payload must be a byte string");
  }
  if (!Array.isArray(rawSigs)) {
    throw new Error("pointer.cbor signatures must be an array");
  }
  const payload = decodeCbor(payloadBytes) as Record<string, unknown>;
  if (!payload || typeof payload !== "object") {
    throw new Error("pointer.cbor payload must be a map");
  }
  const schema = payload.schema;
  const role = payload.role;
  const algorithm = payload.algorithm;
  if (schema !== 1 || role !== "pointer" || algorithm !== "sha256") {
    throw new Error("pointer.cbor payload must have schema=1, role=pointer, algorithm=sha256");
  }
  const rawTools = payload.tools as Record<string, Record<string, unknown>> | undefined;
  if (!rawTools || typeof rawTools !== "object") {
    throw new Error("pointer.cbor tools must be a map");
  }
  const tools: Record<string, PointerToolEntry> = {};
  for (const [name, entry] of Object.entries(rawTools)) {
    if (!entry || typeof entry !== "object") {
      throw new Error(`pointer.cbor tools.${name} must be a map`);
    }
    const core = entry.core;
    const record = entry.record;
    if (!(core instanceof Uint8Array) || core.length !== DIGEST_SIZE) {
      throw new Error(`pointer.cbor tools.${name}.core must be 32 bytes`);
    }
    if (!(record instanceof Uint8Array) || record.length !== DIGEST_SIZE) {
      throw new Error(`pointer.cbor tools.${name}.record must be 32 bytes`);
    }
    const mapped: PointerToolEntry = {
      core: `${algorithm}:${bytesToHex(core)}`,
      record: `${algorithm}:${bytesToHex(record)}`,
    };
    if (entry.surface !== undefined) {
      if (!(entry.surface instanceof Uint8Array) || entry.surface.length !== DIGEST_SIZE) {
        throw new Error(`pointer.cbor tools.${name}.surface must be 32 bytes`);
      }
      mapped.surface = `${algorithm}:${bytesToHex(entry.surface)}`;
    }
    tools[name] = mapped;
  }
  const signatures: PointerSignature[] = rawSigs.map((item) => {
    const entry = item as Record<string, unknown>;
    if (
      !entry ||
      typeof entry.alg !== "string" ||
      typeof entry.keyid !== "string" ||
      !(entry.sig instanceof Uint8Array)
    ) {
      throw new Error("pointer.cbor signature entry must have alg, keyid, and byte sig");
    }
    return {
      alg: entry.alg,
      keyid: entry.keyid,
      sig: bytesToHex(entry.sig),
    };
  });
  const doc: PointerDocument = {
    schema,
    role,
    algorithm,
    tools,
    signatures,
  };
  if (typeof payload.version === "number") doc.version = payload.version;
  if (typeof payload.expires === "string") doc.expires = payload.expires;
  return doc;
}

export class StrongroomClient {
  private readonly cache = new Map<string, unknown>();
  private indexesPromise: Promise<IdxTable[]> | null = null;

  private async loadIndexes(): Promise<IdxTable[]> {
    if (this.indexesPromise) return this.indexesPromise;
    this.indexesPromise = (async () => {
      try {
        const res = await fetch("/listing.cbor", { cache: "no-cache" });
        if (!res.ok) return [];
        const listing = decodeCbor(new Uint8Array(await res.arrayBuffer())) as {
          packs?: string[];
        };
        const packs = Array.isArray(listing.packs) ? listing.packs : [];
        const out: IdxTable[] = [];
        for (const packName of packs) {
          const idxKey = `objects/pack/${packName.replace(/\.pack$/, "")}.idx`;
          const idxRes = await fetch(`/${idxKey}`);
          if (!idxRes.ok) continue;
          const bytes = new Uint8Array(await idxRes.arrayBuffer());
          out.push(parsePackIndex(`objects/pack/${packName}`, bytes));
        }
        return out;
      } catch {
        return [];
      }
    })();
    return this.indexesPromise;
  }

  async fetchPointerOptional(relPath = "pointer.cbor"): Promise<PointerDocument | null> {
    try {
      const res = await fetch(`/${relPath}`, { cache: "no-cache" });
      if (!res.ok) return null;
      return decodePointerEnvelope(new Uint8Array(await res.arrayBuffer()));
    } catch {
      return null;
    }
  }

  async fetchJsonOptional<T>(relPath: string): Promise<T | null> {
    try {
      const res = await fetch(`/${relPath}`, { cache: "no-cache" });
      if (!res.ok) return null;
      return (await res.json()) as T;
    } catch {
      return null;
    }
  }

  async fetchTextOptional(relPath: string): Promise<string | null> {
    try {
      const res = await fetch(`/${relPath}`, { cache: "no-cache" });
      if (!res.ok) return null;
      return await res.text();
    } catch {
      return null;
    }
  }

  async fetchObject<T>(digest: string): Promise<T> {
    if (this.cache.has(digest)) {
      return this.cache.get(digest) as T;
    }
    const colon = digest.indexOf(":");
    if (colon <= 0) throw new Error(`Invalid digest: ${digest}`);
    const algorithm = digest.slice(0, colon);
    const hex = digest.slice(colon + 1);
    const digestBytes = hexToBytes(hex);

    const indexes = await this.loadIndexes();
    for (const idx of indexes) {
      const hit = lookupPackIndex(idx, digestBytes);
      if (!hit) continue;
      const maxEnd =
        hit.endOffset !== null
          ? hit.endOffset - 1
          : hit.offset + ENTRY_HEADER_SIZE + hit.plainSize - 1;
      const res = await fetch(`/${idx.packKey}`, {
        headers: { Range: `bytes=${hit.offset}-${maxEnd}` },
      });
      if (!res.ok) {
        throw new Error(`HTTP ${res.status} loading packed tool data`);
      }
      const payload = decodePackEntry(new Uint8Array(await res.arrayBuffer()));
      const data = normalizeSrt1Tree(decodeCbor(payload), algorithm) as T;
      this.cache.set(digest, data);
      return data;
    }

    const relPath = objectPath(digest);
    const res = await fetch(`/${relPath}`);
    if (!res.ok) {
      throw new Error(`HTTP ${res.status} loading tool data`);
    }
    const data = normalizeSrt1Tree(
      decodeCbor(new Uint8Array(await res.arrayBuffer())),
      algorithm,
    ) as T;
    this.cache.set(digest, data);
    return data;
  }
}
