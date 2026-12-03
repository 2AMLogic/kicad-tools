/** The producer's manufacturing-manifest digest (board_readiness.readiness_input_hash).
 * Keep the ordinary site build independent of Python and the native toolchain.
 */
import { createHash } from "node:crypto";
import { posix } from "node:path";

type Json = null | boolean | number | string | Json[] | { [key: string]: Json };

export function isManufacturingManifest(name: string): boolean {
  const path = posix.normalize(name);
  return posix.basename(path) === "manifest.json" && posix.basename(posix.dirname(path)) === "manufacturing";
}

// json.loads(bytes) recognizes UTF-8, UTF-16 and UTF-32, with or without a BOM.
function jsonText(raw: Buffer): string {
  const word = raw.length >= 4 ? raw.readUInt32BE() : undefined;
  const half = raw.length >= 2 ? raw.readUInt16BE() : undefined;
  const utf32BE = word !== undefined && (word === 0x0000feff || word >>> 8 === 0);
  const utf32LE = word !== undefined && (word === 0xfffe0000 || (word & 0xffffff) === 0);
  if (utf32BE || utf32LE) {
    if (raw.length % 4) throw new SyntaxError("Incomplete UTF-32 code point");
    let text = "";
    for (let i = 0; i < raw.length; i += 4) {
      const point = utf32BE ? raw.readUInt32BE(i) : raw.readUInt32LE(i);
      if (i || point !== 0xfeff) text += String.fromCodePoint(point);
    }
    return text;
  }
  const encoding = half === 0xfeff || raw[0] === 0 ? "utf-16be"
    : half === 0xfffe || raw[1] === 0 ? "utf-16le" : "utf-8";
  return new TextDecoder(encoding, { fatal: true }).decode(raw);
}

function asciiString(value: string): string {
  return JSON.stringify(value).replace(/[\u007f-\uffff]/g, unit =>
    "\\u" + unit.charCodeAt(0).toString(16).padStart(4, "0"));
}

// Python sorts the original keys by Unicode code point. UTF-16 string sort and
// JavaScript object enumeration (which puts integer-like keys first) both differ.
function compareKeys(left: string, right: string): number {
  let i = 0;
  while (i < left.length && i < right.length) {
    const a = left.codePointAt(i)!;
    const b = right.codePointAt(i)!;
    if (a !== b) return a - b;
    i += a > 0xffff ? 2 : 1;
  }
  return left.length - right.length;
}

function pythonNumber(token: string): string {
  if (token === "NaN" || token === "Infinity" || token === "-Infinity") return token;
  if (!/^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$/.test(token)) {
    throw new SyntaxError("Invalid JSON number");
  }
  if (!/[.eE]/.test(token)) {
    // CPython's default integer-string conversion limit applies to json.loads.
    if (token.replace(/^-/, "").length > 4300) throw new SyntaxError("Integer exceeds the producer limit");
    return token === "-0" ? "0" : token;
  }
  const number = Number(token);
  if (!Number.isFinite(number)) return String(number);
  if (Object.is(number, -0)) return "-0.0";
  const [mantissa, power] = number.toExponential().split("e");
  const exponent = Number(power);
  if (exponent < -4 || exponent >= 16) {
    return mantissa + "e" + (exponent < 0 ? "-" : "+") + String(Math.abs(exponent)).padStart(2, "0");
  }
  return Number.isInteger(number) ? String(number) + ".0" : String(number);
}

function canonicalManifest(raw: Buffer): string | undefined {
  // Preserve number tokens before JSON.parse rounds integers and conflates
  // 1 with 1.0. It still parses every object, key, string and array itself.
  const numbers: string[] = [];
  const source = jsonText(raw).replace(/"(?:\\[\s\S]|[^"\\])*"|[^\s[\]{},:"]+/g, token => {
    if (token.startsWith('"') || token === "true" || token === "false" || token === "null") return token;
    return String(numbers.push(pythonNumber(token)) - 1);
  });
  const manifest: Json = JSON.parse(source);
  if (manifest === null || typeof manifest !== "object" || Array.isArray(manifest)) return;
  delete manifest.tapeout;

  function encode(value: Json): string {
    if (typeof value === "number") return numbers[value];
    if (typeof value === "string") return asciiString(value);
    if (value === null || typeof value === "boolean") return String(value);
    if (Array.isArray(value)) return "[" + value.map(encode).join(",") + "]";
    const fields = Object.keys(value).sort(compareKeys).map(key => asciiString(key) + ":" + encode(value[key]));
    return "{" + fields.join(",") + "}";
  }
  return encode(manifest);
}

export function readinessInputHashMatches(name: string, raw: Buffer, expected: unknown): boolean {
  const hash = (value: Buffer | string) => createHash("sha256").update(value).digest("hex");
  if (hash(raw) === expected) return true; // All ordinary inputs and legacy manifest receipts.
  if (!isManufacturingManifest(name)) return false;
  try {
    const canonical = canonicalManifest(raw);
    return canonical !== undefined && hash(canonical) === expected;
  } catch {
    return false; // Unparseable manifests have only their raw digest.
  }
}
