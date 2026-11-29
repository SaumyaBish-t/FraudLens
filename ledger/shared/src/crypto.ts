// Mirror of fraudlens/contracts/crypto.py. Must match contracts/fixtures/crypto_vectors.json byte for byte.
import { createHash, createHmac, timingSafeEqual } from "node:crypto";

const IFSC_RE = /^[A-Z]{4}0[A-Z0-9]{6}$/;
const VPA_RE = /^[a-z0-9._-]{2,256}@[a-z][a-z0-9]{1,63}$/;

// ------------------------------------------------------------------ canonical JSON

export type Json = null | boolean | number | string | Json[] | { [k: string]: Json };

function canon(v: Json): string {
  if (v === null || typeof v === "boolean" || typeof v === "string") return JSON.stringify(v);
  if (typeof v === "number") {
    if (!Number.isSafeInteger(v)) throw new TypeError("only safe integers allowed in canonical JSON (use paise)");
    return String(v);
  }
  if (Array.isArray(v)) return `[${v.map(canon).join(",")}]`;
  const keys = Object.keys(v);
  for (const k of keys) {
    if (!/^[\x00-\x7f]*$/.test(k)) throw new TypeError("canonical JSON keys must be ASCII");
  }
  keys.sort();
  return `{${keys.map((k) => `${JSON.stringify(k)}:${canon(v[k] as Json)}`).join(",")}}`;
}

/** Floats -> fixed 6-decimal strings before hashing (mirror of Python to_hashable). */
export function toHashable(v: Json): Json {
  if (v === null || typeof v === "boolean" || typeof v === "string") return v;
  if (typeof v === "number") return Number.isInteger(v) ? v : v.toFixed(6);
  if (Array.isArray(v)) return v.map(toHashable);
  return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, toHashable(x)]));
}

export function canonicalJson(v: Json): Buffer {
  return Buffer.from(canon(v), "utf8");
}

export function sha256Hex(data: Buffer | string): string {
  return createHash("sha256").update(data).digest("hex");
}

// ------------------------------------------------------------------ fingerprints

export type IdKind = "account" | "vpa" | "device";

export function normalizeIdentifier(kind: IdKind, value: string, ifsc?: string): string {
  if (kind === "account") {
    if (ifsc === undefined) throw new Error("account fingerprints need an IFSC");
    const i = ifsc.trim().toUpperCase();
    if (!IFSC_RE.test(i)) throw new Error(`bad IFSC: ${ifsc}`);
    const acct = value.replace(/\s+/g, "");
    if (!/^\d{6,18}$/.test(acct)) throw new Error("account number must be 6-18 digits");
    return `ACCT|${i}|${acct}`;
  }
  if (kind === "vpa") {
    const v = value.trim().toLowerCase();
    if (!VPA_RE.test(v)) throw new Error(`bad VPA: ${value}`);
    return `VPA|${v}`;
  }
  const d = value.trim().toLowerCase();
  if (!d) throw new Error("empty device id");
  return `DEV|${d}`;
}

export function fingerprint(key: Buffer, kind: IdKind, value: string, ifsc?: string): string {
  if (key.length < 32) throw new Error("HMAC key must be at least 32 bytes");
  return createHmac("sha256", key).update(normalizeIdentifier(kind, value, ifsc), "utf8").digest("hex");
}

// ------------------------------------------------------------------ Merkle

export interface ProofStep {
  side: "L" | "R";
  hash: string;
}

export function merkleLeaf(item: Json): Buffer {
  return createHash("sha256").update(Buffer.concat([Buffer.from([0x00]), canonicalJson(item)])).digest();
}

function node(l: Buffer, r: Buffer): Buffer {
  return createHash("sha256").update(Buffer.concat([Buffer.from([0x01]), l, r])).digest();
}

function levels(leaves: Buffer[]): Buffer[][] {
  if (leaves.length === 0) throw new Error("Merkle tree needs at least one leaf");
  const out: Buffer[][] = [leaves];
  while (out[out.length - 1]!.length > 1) {
    const cur = out[out.length - 1]!;
    const nxt: Buffer[] = [];
    for (let i = 0; i + 1 < cur.length; i += 2) nxt.push(node(cur[i]!, cur[i + 1]!));
    if (cur.length % 2 === 1) nxt.push(cur[cur.length - 1]!);
    out.push(nxt);
  }
  return out;
}

export function merkleRoot(items: Json[]): string {
  const lv = levels(items.map(merkleLeaf));
  return lv[lv.length - 1]![0]!.toString("hex");
}

export function merkleProof(items: Json[], index: number): ProofStep[] {
  if (index < 0 || index >= items.length) throw new RangeError("leaf index out of range");
  const lv = levels(items.map(merkleLeaf));
  const proof: ProofStep[] = [];
  let idx = index;
  for (const level of lv.slice(0, -1)) {
    const sib = idx ^ 1;
    if (sib < level.length) proof.push({ side: sib < idx ? "L" : "R", hash: level[sib]!.toString("hex") });
    idx = Math.floor(idx / 2);
  }
  return proof;
}

export function verifyMerkleProof(item: Json, proof: ProofStep[], rootHex: string): boolean {
  let h = merkleLeaf(item);
  for (const s of proof) {
    const sib = Buffer.from(s.hash, "hex");
    h = s.side === "L" ? node(sib, h) : node(h, sib);
  }
  const root = Buffer.from(rootHex, "hex");
  return root.length === h.length && timingSafeEqual(h, root);
}
