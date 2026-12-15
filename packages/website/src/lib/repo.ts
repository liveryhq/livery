import fs from "node:fs";
import path from "node:path";

export interface PackageFacts {
  readonly dir: string;
  readonly distribution: string;
  readonly version: string;
  readonly minor: string;
  readonly status: string;
  readonly description: string;
}

const REPO_ROOT = path.resolve(process.cwd(), "..", "..");
export const DOCS_ORIGIN = "https://docs.livery.sh";

function readRepoFile(relativePath: string): string {
  const fullPath = path.join(REPO_ROOT, relativePath);
  if (!fs.existsSync(fullPath)) {
    throw new Error(`packages/website: expected repository file missing: ${relativePath}`);
  }
  return fs.readFileSync(fullPath, "utf-8");
}

function parsePyproject(relativeDir: string): PackageFacts {
  const text = readRepoFile(path.join(relativeDir, "pyproject.toml"));
  const nameMatch = text.match(/^name\s*=\s*"([^"]+)"/m);
  const versionMatch = text.match(/^version\s*=\s*"([^"]+)"/m);
  const descMatch = text.match(/^description\s*=\s*"([^"]+)"/m);
  const statusMatch = text.match(/Development Status :: \d+ - ([^"]+)/);

  if (!nameMatch || !versionMatch || !descMatch) {
    throw new Error(
      `packages/website: could not parse name/version/description from ${relativeDir}/pyproject.toml`,
    );
  }
  const version = versionMatch[1];
  const parts = version.split(".");
  const minor = parts.length >= 2 ? `${parts[0]}.${parts[1]}` : version;
  const status = statusMatch ? statusMatch[1] : "Pre-1.0";

  return {
    dir: relativeDir,
    distribution: nameMatch[1],
    version,
    minor,
    status,
    description: descMatch[1],
  };
}

export function readHeroTasksExample(): string {
  const text = readRepoFile("packages/footman/docs/examples/index.py");
  const startMarker = "# --8<-- [start:part-1]";
  const endMarker = "# --8<-- [end:part-1]";
  const start = text.indexOf(startMarker);
  const end = text.indexOf(endMarker);
  if (start === -1 || end === -1 || end <= start) {
    throw new Error(
      "packages/website: could not locate part-1 markers in packages/footman/docs/examples/index.py",
    );
  }
  return text.slice(start + startMarker.length, end).trim();
}

export function readWorkspaceFacts(): {
  readonly footman: PackageFacts;
  readonly toolroom: PackageFacts;
  readonly toolroomStore: PackageFacts;
  readonly workshop: PackageFacts;
  readonly forge: PackageFacts;
  readonly strongroom: PackageFacts;
  readonly git: PackageFacts;
  readonly extensionCount: number;
  readonly heroTasksCode: string;
} {
  const extensionsDir = path.join(REPO_ROOT, "packages", "extensions");
  const extensionCount = fs
    .readdirSync(extensionsDir, { withFileTypes: true })
    .filter((entry) => entry.isDirectory() && !entry.name.startsWith(".")).length;

  return {
    footman: parsePyproject("packages/footman"),
    toolroom: parsePyproject("packages/toolroom"),
    toolroomStore: parsePyproject("packages/toolroom-env"),
    workshop: parsePyproject("packages/workshop"),
    forge: parsePyproject("packages/forge"),
    strongroom: parsePyproject("packages/strongroom"),
    git: parsePyproject("packages/git"),
    extensionCount,
    heroTasksCode: readHeroTasksExample(),
  };
}

export const SUPPORTED_SHELLS: readonly string[] = [
  "fish",
  "zsh",
  "bash",
  "PowerShell",
  "nushell",
];

function findExtensionToml(dir: string): string | null {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isFile() && entry.name === "extension.toml") return full;
    if (entry.isDirectory() && !entry.name.startsWith(".") && entry.name !== "__pycache__") {
      const found = findExtensionToml(full);
      if (found) return found;
    }
  }
  return null;
}

export function readExtensionRequires(): Record<string, string[]> {
  const extensionsDir = path.join(REPO_ROOT, "packages", "extensions");
  const result: Record<string, string[]> = {};
  for (const entry of fs.readdirSync(extensionsDir, { withFileTypes: true })) {
    if (!entry.isDirectory() || entry.name.startsWith(".")) continue;
    const srcDir = path.join(extensionsDir, entry.name, "src");
    if (!fs.existsSync(srcDir)) continue;
    const tomlPath = findExtensionToml(srcDir);
    if (!tomlPath) continue;
    const text = fs.readFileSync(tomlPath, "utf-8");
    const section = text.match(/\[extension\]([\s\S]*?)(?=\n\[|$)/);
    if (!section) continue;
    const reqMatch = section[1].match(/^requires\s*=\s*\[([^\]]*)\]/m);
    if (!reqMatch) continue;
    const deps = [...reqMatch[1].matchAll(/"([^"]+)"/g)].map((m) => m[1]);
    if (deps.length > 0) {
      result[entry.name] = deps;
    }
  }
  return result;
}
