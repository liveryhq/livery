/**
 * Minimal zero-dependency TOML parser for reading extension.toml and pyproject.toml
 * files at Astro build time.
 */

export type TomlValue =
  | string
  | number
  | boolean
  | TomlValue[]
  | { [key: string]: TomlValue };

export type TomlTable = { [key: string]: TomlValue };

function stripComment(line: string): string {
  let inSingle = false;
  let inDouble = false;
  let escaped = false;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (escaped) {
      escaped = false;
      continue;
    }
    if (ch === "\\" && inDouble) {
      escaped = true;
      continue;
    }
    if (ch === "'" && !inDouble) {
      inSingle = !inSingle;
      continue;
    }
    if (ch === '"' && !inSingle) {
      inDouble = !inDouble;
      continue;
    }
    if (ch === "#" && !inSingle && !inDouble) {
      return line.slice(0, i);
    }
  }
  return line;
}

function splitKeyPath(raw: string): string[] {
  const parts: string[] = [];
  let cur = "";
  let quote: string | null = null;
  let escaped = false;
  for (let i = 0; i < raw.length; i++) {
    const ch = raw[i];
    if (escaped) {
      cur += ch;
      escaped = false;
      continue;
    }
    if (ch === "\\" && quote === '"') {
      escaped = true;
      continue;
    }
    if (quote) {
      if (ch === quote) {
        quote = null;
      } else {
        cur += ch;
      }
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      continue;
    }
    if (ch === ".") {
      parts.push(cur.trim());
      cur = "";
      continue;
    }
    cur += ch;
  }
  if (cur.trim() || raw.endsWith('""') || raw.endsWith("''")) {
    parts.push(cur.trim());
  }
  return parts;
}

function ensureTable(root: TomlTable, pathParts: string[]): TomlTable {
  let cur: TomlTable = root;
  for (const part of pathParts) {
    const existing = cur[part];
    if (existing && typeof existing === "object" && !Array.isArray(existing)) {
      cur = existing as TomlTable;
    } else {
      const next: TomlTable = {};
      cur[part] = next;
      cur = next;
    }
  }
  return cur;
}

function parseBasicString(raw: string): string {
  let out = "";
  for (let i = 0; i < raw.length; i++) {
    const ch = raw[i];
    if (ch === "\\" && i + 1 < raw.length) {
      const next = raw[++i];
      if (next === "n") out += "\n";
      else if (next === "t") out += "\t";
      else if (next === "r") out += "\r";
      else if (next === '"') out += '"';
      else if (next === "\\") out += "\\";
      else out += next;
    } else {
      out += ch;
    }
  }
  return out;
}

function splitTopLevel(text: string, sep: string): string[] {
  const items: string[] = [];
  let cur = "";
  let depth = 0;
  let quote: string | null = null;
  let escaped = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (escaped) {
      cur += ch;
      escaped = false;
      continue;
    }
    if (ch === "\\" && quote === '"') {
      cur += ch;
      escaped = true;
      continue;
    }
    if (quote) {
      cur += ch;
      if (ch === quote) quote = null;
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      cur += ch;
      continue;
    }
    if (ch === "[" || ch === "{") {
      depth++;
      cur += ch;
      continue;
    }
    if (ch === "]" || ch === "}") {
      depth--;
      cur += ch;
      continue;
    }
    if (ch === sep && depth === 0) {
      items.push(cur);
      cur = "";
      continue;
    }
    cur += ch;
  }
  if (cur.trim()) items.push(cur);
  return items;
}

function parseValue(raw: string): TomlValue {
  const v = raw.trim();
  if (v.startsWith('"""') && v.endsWith('"""') && v.length >= 6) {
    let inner = v.slice(3, -3);
    if (inner.startsWith("\n")) inner = inner.slice(1);
    return parseBasicString(inner);
  }
  if (v.startsWith("'''") && v.endsWith("'''") && v.length >= 6) {
    let inner = v.slice(3, -3);
    if (inner.startsWith("\n")) inner = inner.slice(1);
    return inner;
  }
  if (v.startsWith('"') && v.endsWith('"') && v.length >= 2) {
    return parseBasicString(v.slice(1, -1));
  }
  if (v.startsWith("'") && v.endsWith("'") && v.length >= 2) {
    return v.slice(1, -1);
  }
  if (v === "true") return true;
  if (v === "false") return false;
  if (/^[+-]?\d+(?:_\d+)*$/.test(v)) return Number(v.replaceAll("_", ""));
  if (v.startsWith("[") && v.endsWith("]")) {
    const inner = v.slice(1, -1).trim();
    if (!inner) return [];
    return splitTopLevel(inner, ",")
      .map((s) => s.trim())
      .filter(Boolean)
      .map(parseValue);
  }
  if (v.startsWith("{") && v.endsWith("}")) {
    const inner = v.slice(1, -1).trim();
    const obj: TomlTable = {};
    if (!inner) return obj;
    for (const pair of splitTopLevel(inner, ",")) {
      const idx = pair.indexOf("=");
      if (idx === -1) continue;
      const kParts = splitKeyPath(pair.slice(0, idx).trim());
      const val = parseValue(pair.slice(idx + 1));
      const target = ensureTable(obj, kParts.slice(0, -1));
      target[kParts[kParts.length - 1]] = val;
    }
    return obj;
  }
  return v;
}

function balanceDelta(text: string): number {
  let depth = 0;
  let quote: string | null = null;
  let escaped = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (escaped) {
      escaped = false;
      continue;
    }
    if (ch === "\\" && quote === '"') {
      escaped = true;
      continue;
    }
    if (quote) {
      if (ch === quote) quote = null;
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      continue;
    }
    if (ch === "[" || ch === "{") depth++;
    else if (ch === "]" || ch === "}") depth--;
  }
  return depth;
}

export function parseToml(source: string): TomlTable {
  const root: TomlTable = {};
  let current: TomlTable = root;
  const lines = source.replace(/\r\n/g, "\n").split("\n");

  for (let i = 0; i < lines.length; i++) {
    const cleaned = stripComment(lines[i]).trim();
    if (!cleaned) continue;

    if (cleaned.startsWith("[[") && cleaned.endsWith("]]")) {
      const parts = splitKeyPath(cleaned.slice(2, -2).trim());
      const parent = ensureTable(root, parts.slice(0, -1));
      const leaf = parts[parts.length - 1];
      let arr = parent[leaf];
      if (!Array.isArray(arr)) {
        arr = [];
        parent[leaf] = arr;
      }
      const next: TomlTable = {};
      arr.push(next);
      current = next;
      continue;
    }

    if (cleaned.startsWith("[") && cleaned.endsWith("]")) {
      const parts = splitKeyPath(cleaned.slice(1, -1).trim());
      current = ensureTable(root, parts);
      continue;
    }

    const eqIdx = cleaned.indexOf("=");
    if (eqIdx === -1) continue;
    const keyParts = splitKeyPath(cleaned.slice(0, eqIdx).trim());
    let rawVal = cleaned.slice(eqIdx + 1).trim();

    if (
      (rawVal.startsWith('"""') && !(rawVal.length >= 6 && rawVal.endsWith('"""'))) ||
      (rawVal.startsWith("'''") && !(rawVal.length >= 6 && rawVal.endsWith("'''")))
    ) {
      const delim = rawVal.slice(0, 3);
      const chunks = [rawVal];
      while (i + 1 < lines.length) {
        i++;
        chunks.push(lines[i]);
        if (lines[i].trimEnd().endsWith(delim)) break;
      }
      rawVal = chunks.join("\n");
    } else {
      let depth = balanceDelta(rawVal);
      while (depth > 0 && i + 1 < lines.length) {
        i++;
        const nextClean = stripComment(lines[i]).trim();
        if (!nextClean) continue;
        rawVal += " " + nextClean;
        depth += balanceDelta(nextClean);
      }
    }

    const target = ensureTable(current, keyParts.slice(0, -1));
    target[keyParts[keyParts.length - 1]] = parseValue(rawVal);
  }

  return root;
}
