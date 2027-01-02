import fs from "node:fs";
import path from "node:path";
import communityRaw from "../data/community.json";
import { parseToml, type TomlTable, type TomlValue } from "./toml";

export interface PackageTypeRecord {
  id: string;
  desc: string;
}

export interface ExtensionRecord {
  name: string;
  origin: "official" | "third-party";
  author: string;
  dist: string;
  version: string;
  repo: string;
  docs: string;
  example: string;
  api_version: number;
  plugin: boolean;
  requires: string[];
  dormant_until: string;
  tags: string[];
  description: string;
  phases: Record<string, string[]>;
  package_types: PackageTypeRecord[];
  combines_with: string[];
  tools: string[];
  config_tables: string[];
}

export const CORE_TAGS: readonly string[] = [
  "python",
  "cpp",
  "rust",
  "web",
  "markdown",
  "linter",
  "formatter",
  "typechecker",
  "testing",
  "coverage",
  "build",
  "packaging",
  "bindings",
  "docs",
  "deploy",
  "workflow",
  "git",
  "ai",
  "dx",
];

const PHASE_DECLARATION_KEYS = new Set([
  "level",
  "gated",
  "after",
  "verb",
  "keys",
  "doc",
]);

const OFFICIAL_EXAMPLE_MAP: Record<string, string> = {
  astro: "example-web",
  cloudflare: "example-web",
  rumdl: "example-web",
  ssh: "example-web",
  typos: "example-web",
  "clang-format": "example-native",
  "clang-tidy": "example-native",
  clippy: "example-rust",
  cmake: "example-native",
  conan: "example-native",
  cpp: "example-native",
  criterion: "example-rust",
  kani: "example-rust",
  lfs: "example-native",
  maturin: "example-rust",
  nanobind: "example-native",
  nextest: "example-rust",
  rust: "example-rust",
  rustfmt: "example-rust",
  "scikit-build-core": "example-native",
};

function asTable(val: TomlValue | undefined): TomlTable {
  if (val && typeof val === "object" && !Array.isArray(val)) {
    return val as TomlTable;
  }
  return {};
}

function asStrings(val: TomlValue | undefined): string[] {
  if (!Array.isArray(val)) return [];
  return val.filter((v): v is string => typeof v === "string");
}

function asString(val: TomlValue | undefined, fallback = ""): string {
  return typeof val === "string" ? val : fallback;
}

function asNumber(val: TomlValue | undefined, fallback = 1): number {
  return typeof val === "number" ? val : fallback;
}

function findExtensionToml(dir: string): string | null {
  const srcDir = path.join(dir, "src");
  if (!fs.existsSync(srcDir)) return null;
  const stack = [srcDir];
  while (stack.length > 0) {
    const cur = stack.pop()!;
    for (const entry of fs.readdirSync(cur, { withFileTypes: true })) {
      const full = path.join(cur, entry.name);
      if (entry.isDirectory()) {
        stack.push(full);
      } else if (entry.name === "extension.toml") {
        return full;
      }
    }
  }
  return null;
}

function loadOfficialExtensions(): ExtensionRecord[] {
  const extensionsRoot = path.resolve(import.meta.dirname, "../../../extensions");
  if (!fs.existsSync(extensionsRoot)) return [];

  const records: ExtensionRecord[] = [];
  const entries = fs
    .readdirSync(extensionsRoot, { withFileTypes: true })
    .filter((e) => e.isDirectory())
    .sort((a, b) => a.name.localeCompare(b.name));

  for (const entry of entries) {
    const pkgDir = path.join(extensionsRoot, entry.name);
    const extPath = findExtensionToml(pkgDir);
    const pyPath = path.join(pkgDir, "pyproject.toml");
    if (!extPath || !fs.existsSync(pyPath)) continue;

    const extToml = parseToml(fs.readFileSync(extPath, "utf-8"));
    const pyToml = parseToml(fs.readFileSync(pyPath, "utf-8"));

    const identity = asTable(extToml.extension);
    const project = asTable(pyToml.project);

    const phasesRaw = asTable(extToml.phases);
    const phases: Record<string, string[]> = {};
    for (const [phaseName, phaseVal] of Object.entries(phasesRaw)) {
      const phaseTable = asTable(phaseVal);
      const steps = Object.entries(phaseTable)
        .filter(
          ([k, v]) =>
            !PHASE_DECLARATION_KEYS.has(k) &&
            v &&
            typeof v === "object" &&
            !Array.isArray(v),
        )
        .map(([k]) => k)
        .sort();
      if (steps.length > 0) {
        phases[phaseName] = steps;
      }
    }

    const presetsRaw = asTable(extToml.presets);
    const package_types: PackageTypeRecord[] = Object.entries(presetsRaw)
      .map(([id, val]) => {
        const tbl = asTable(val);
        return { id, desc: asString(tbl.doc) };
      })
      .sort((a, b) => a.id.localeCompare(b.id));

    const forRaw = asTable(extToml.for);
    const combines_with = Object.keys(forRaw).sort();

    const toolroom = asTable(extToml.toolroom);
    const tools = asStrings(toolroom.requires);

    const contract = asTable(extToml.contract);
    const config_tables: string[] = [];
    for (const k of Object.keys(asTable(contract.root)).sort()) {
      config_tables.push(`[${k}]`);
    }
    for (const k of Object.keys(asTable(contract.package)).sort()) {
      config_tables.push(`package [${k}]`);
    }

    const name = entry.name;
    records.push({
      name,
      origin: "official",
      author: "livery",
      dist: asString(project.name, `livery-extensions-${name}`),
      version: asString(project.version, "0.0.0"),
      repo: "https://github.com/liveryhq/livery",
      docs: `https://docs.livery.sh/packages/extensions/${name}/`,
      example: OFFICIAL_EXAMPLE_MAP[name] ?? "example-python",
      api_version: asNumber(identity["api-version"], 1),
      plugin: Boolean(asString(identity.plugin)),
      requires: asStrings(identity.requires),
      dormant_until: asString(identity["dormant-until"]),
      tags: asStrings(identity.tags),
      description: asString(identity.description).trim(),
      phases,
      package_types,
      combines_with,
      tools,
      config_tables,
    });
  }

  return records;
}

export function loadExtensionsCatalog(): ExtensionRecord[] {
  const official = loadOfficialExtensions();
  const community = (communityRaw as ExtensionRecord[]).map((item) => ({
    ...item,
    origin: "third-party" as const,
  }));
  return [...official, ...community];
}
