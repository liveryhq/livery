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

export interface ShellCast {
  readonly id: string;
  readonly label: string;
  readonly src: string;
  readonly alt: string;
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
    toolroomStore: parsePyproject("packages/toolroom-store"),
    workshop: parsePyproject("packages/workshop"),
    forge: parsePyproject("packages/forge"),
    strongroom: parsePyproject("packages/strongroom"),
    git: parsePyproject("packages/git"),
    extensionCount,
    heroTasksCode: readHeroTasksExample(),
  };
}

const CAST_ALT =
  "Animated terminal session: fm Tab lists every task with its summary, deploy --branch Tab completes to real git branches, and --region Tab offers values from Literal";

export const SHELL_CASTS: readonly ShellCast[] = [
  {
    id: "fish",
    label: "fish",
    src: `${DOCS_ORIGIN}/packages/footman/shots/hero-fish-cast.svg`,
    alt: CAST_ALT,
  },
  {
    id: "zsh",
    label: "zsh",
    src: `${DOCS_ORIGIN}/packages/footman/shots/hero-zsh-cast.svg`,
    alt: CAST_ALT,
  },
  {
    id: "bash",
    label: "bash",
    src: `${DOCS_ORIGIN}/packages/footman/shots/hero-bash-cast.svg`,
    alt: CAST_ALT,
  },
  {
    id: "pwsh",
    label: "PowerShell",
    src: `${DOCS_ORIGIN}/packages/footman/shots/hero-pwsh-cast.svg`,
    alt: CAST_ALT,
  },
  {
    id: "nushell",
    label: "nushell",
    src: `${DOCS_ORIGIN}/packages/footman/shots/hero-nushell-cast.svg`,
    alt: CAST_ALT,
  },
];
