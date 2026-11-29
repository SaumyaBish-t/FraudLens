// In-memory KV for MockLedger and tests. Optional JSON file persistence.
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";

import type { KV } from "./engine.ts";

interface Snapshot {
  pub: Record<string, string>;
  priv: Record<string, Record<string, string>>;
}

export class MemoryKV implements KV {
  pub = new Map<string, string>();
  priv = new Map<string, Map<string, string>>();
  file: string | null;

  constructor(file: string | null = null) {
    this.file = file;
    if (file && existsSync(file)) {
      const snap = JSON.parse(readFileSync(file, "utf8")) as Snapshot;
      this.pub = new Map(Object.entries(snap.pub));
      this.priv = new Map(Object.entries(snap.priv).map(([c, m]) => [c, new Map(Object.entries(m))]));
    }
  }

  async get(key: string) {
    return this.pub.get(key);
  }

  async put(key: string, value: string) {
    this.pub.set(key, value);
    this.persist();
  }

  async range(prefix: string) {
    return [...this.pub.keys()].filter((k) => k.startsWith(prefix)).sort().map((k) => this.pub.get(k)!);
  }

  async getPrivate(collection: string, key: string) {
    return this.priv.get(collection)?.get(key);
  }

  async putPrivate(collection: string, key: string, value: string) {
    if (!this.priv.has(collection)) this.priv.set(collection, new Map());
    this.priv.get(collection)!.set(key, value);
    this.persist();
  }

  async rangePrivate(collection: string, prefix: string) {
    const m = this.priv.get(collection);
    if (!m) return [];
    return [...m.keys()].filter((k) => k.startsWith(prefix)).sort().map((k) => m.get(k)!);
  }

  private persist() {
    if (!this.file) return;
    mkdirSync(dirname(this.file), { recursive: true });
    const snap: Snapshot = {
      pub: Object.fromEntries(this.pub),
      priv: Object.fromEntries([...this.priv].map(([c, m]) => [c, Object.fromEntries(m)])),
    };
    writeFileSync(this.file, JSON.stringify(snap));
  }
}
