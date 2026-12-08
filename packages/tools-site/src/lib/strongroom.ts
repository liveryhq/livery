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
}

export interface VersionEntry {
  version: string;
  date?: string;
  "published-at"?: string;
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

export interface FetchLogEntry {
  path: string;
  source: string;
  ms: number;
  at: string;
}

export function objectPath(digest: string): string {
  const idx = digest.indexOf(":");
  if (idx <= 0) {
    throw new Error(`Invalid strongroom digest: ${digest}`);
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
    latest_date: latest?.["published-at"] ?? latest?.date ?? "",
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

export class StrongroomClient {
  private readonly cache = new Map<string, unknown>();
  readonly fetchLog: FetchLogEntry[] = [];
  onLog?: () => void;

  private record(path: string, source: string, ms: number): void {
    this.fetchLog.unshift({
      path,
      source,
      ms: Math.round(ms),
      at: new Date().toISOString().slice(11, 19),
    });
    if (this.fetchLog.length > 60) this.fetchLog.pop();
    this.onLog?.();
  }

  async fetchJsonOptional<T>(relPath: string): Promise<T | null> {
    const t0 = performance.now();
    try {
      const res = await fetch(`/${relPath}`, { cache: "no-cache" });
      if (!res.ok) return null;
      const data = (await res.json()) as T;
      this.record(relPath, "http", performance.now() - t0);
      return data;
    } catch {
      return null;
    }
  }

  async fetchTextOptional(relPath: string): Promise<string | null> {
    const t0 = performance.now();
    try {
      const res = await fetch(`/${relPath}`, { cache: "no-cache" });
      if (!res.ok) return null;
      const text = await res.text();
      this.record(relPath, "http", performance.now() - t0);
      return text;
    } catch {
      return null;
    }
  }

  async fetchObject<T>(digest: string): Promise<T> {
    if (this.cache.has(digest)) {
      return this.cache.get(digest) as T;
    }
    const relPath = objectPath(digest);
    const t0 = performance.now();
    const res = await fetch(`/${relPath}`);
    if (!res.ok) {
      throw new Error(`HTTP ${res.status} fetching /${relPath}`);
    }
    const data = (await res.json()) as T;
    this.cache.set(digest, data);
    this.record(relPath, "immutable", performance.now() - t0);
    return data;
  }
}
