// Ledger gateway: REST + Server-Sent Events over LedgerEngine.
// LEDGER_IMPL=mock (default) runs the engine in-process on MemoryKV.
// LEDGER_IMPL=fabric submits to the FraudLens chaincode on Fabric 2.5 (network/fabric.ts up + deploy).
//
// Identity (demo): headers X-Org-Msp and X-Actor. On Fabric the org comes from the client cert.
// Mock-only: header X-Mock-Now (ISO UTC) overrides the clock so demos and tests can jump ahead.
import { randomBytes } from "node:crypto";
import { resolve } from "node:path";
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";

import { ORG_MSPS, type LedgerEvent, type MspId } from "../../shared/src/contracts.ts";
import { LedgerEngine, LedgerError, type TxCtx } from "../../shared/src/engine.ts";
import { MemoryKV } from "../../shared/src/memoryKv.ts";
import { FabricLedger } from "./fabricLedger.ts";

const STATUS: Record<string, number> = { BAD_REQUEST: 400, FORBIDDEN: 403, NOT_FOUND: 404, BAD_STATE: 409 };
const ORGS = new Set<string>(ORG_MSPS);

export interface GatewayOptions {
  port?: number;
  file?: string | null; // MemoryKV persistence file
  keeperIntervalMs?: number; // 0 disables the keeper loop
  allowMockClock?: boolean;
  corsOrigin?: string;
  /** Use this ledger instead of an in-process engine (e.g. FabricLedger). Same method surface. */
  ledger?: { impl: string; close?: () => void };
}

export interface Gateway {
  server: Server;
  engine: LedgerEngine;
  url: string;
  close(): Promise<void>;
  runKeeper(now?: Date): Promise<LedgerEvent[]>;
}

class HttpError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function readJson(req: IncomingMessage): Promise<Record<string, unknown>> {
  const chunks: Buffer[] = [];
  let size = 0;
  for await (const c of req) {
    size += (c as Buffer).length;
    if (size > 64 * 1024) throw new HttpError(413, "body too large");
    chunks.push(c as Buffer);
  }
  if (!chunks.length) return {};
  try {
    const v = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    if (typeof v !== "object" || v === null || Array.isArray(v)) throw new Error();
    return v as Record<string, unknown>;
  } catch {
    throw new HttpError(400, "body must be a JSON object");
  }
}

export async function startGateway(opts: GatewayOptions = {}): Promise<Gateway> {
  const engine = (opts.ledger ?? new LedgerEngine(new MemoryKV(opts.file ?? null))) as LedgerEngine;
  const impl = opts.ledger?.impl ?? "mock";
  const sse = new Set<ServerResponse>();
  const recent: LedgerEvent[] = []; // replayed to new subscribers so a reloaded UI shows recent activity
  const RECENT_MAX = 100;
  const allowMockClock = opts.allowMockClock ?? true;
  const cors = opts.corsOrigin ?? "*";
  let txSeq = 0;

  const sseLine = (ev: LedgerEvent) => `id: ${ev.event_id}\nevent: ${ev.type}\ndata: ${JSON.stringify(ev)}\n\n`;
  const broadcast = (ev: LedgerEvent) => {
    recent.push(ev);
    if (recent.length > RECENT_MAX) recent.shift();
    const line = sseLine(ev);
    for (const res of sse) res.write(line);
  };

  const ctxFrom = (req: IncomingMessage, keeper = false): TxCtx => {
    const msp = (keeper ? "RegulatorMSP" : String(req.headers["x-org-msp"] ?? "")) as MspId;
    if (!ORGS.has(msp)) throw new HttpError(401, "X-Org-Msp header must name a channel org");
    const actor = keeper ? "keeper" : String(req.headers["x-actor"] ?? "");
    if (!keeper && !/^(analyst:[\w.-]{1,64}|system:[A-Za-z]+MSP)$/.test(actor)) {
      throw new HttpError(401, "X-Actor must be analyst:<id> or system:<MSP>");
    }
    if (actor.startsWith("system:") && actor !== `system:${msp}`) throw new HttpError(403, "system actor must match org");
    let now = new Date();
    const mock = req.headers["x-mock-now"];
    if (mock !== undefined) {
      if (!allowMockClock) throw new HttpError(400, "X-Mock-Now is disabled");
      now = new Date(String(mock));
      if (Number.isNaN(now.getTime())) throw new HttpError(400, "X-Mock-Now must be ISO 8601");
    }
    txSeq += 1;
    return { msp, actor, now, txId: `mock-${String(txSeq).padStart(8, "0")}-${randomBytes(4).toString("hex")}` };
  };

  type Handler = (req: IncomingMessage, params: Record<string, string>, body: Record<string, unknown>) => Promise<unknown>;
  const routes: Array<{ method: string; re: RegExp; keys: string[]; fn: Handler }> = [];
  const route = (method: string, path: string, fn: Handler) => {
    const keys: string[] = [];
    const re = new RegExp("^" + path.replace(/:(\w+)/g, (_, k) => (keys.push(k), "([^/]+)")) + "$");
    routes.push({ method, re, keys, fn });
  };
  const withEvent = <T extends { event: LedgerEvent }>(r: T): Omit<T, "event"> & { event: LedgerEvent } => {
    broadcast(r.event);
    return r;
  };
  const b = (body: Record<string, unknown>) => body as never;

  route("GET", "/health", async () => ({ ok: true, impl }));
  route("POST", "/cases", async (req, _p, body) => withEvent(await engine.openCase(ctxFrom(req), b(body))));
  route("POST", "/cases/:case_id/evidence", async (req, p, body) =>
    withEvent(await engine.anchorEvidence(ctxFrom(req), b({ ...body, case_id: p.case_id }))));
  route("POST", "/cases/:case_id/escalate", async (req, p, body) =>
    withEvent(await engine.escalateCase(ctxFrom(req), b({ ...body, case_id: p.case_id }))));
  route("POST", "/cases/:case_id/close", async (req, p) => withEvent(await engine.closeCase(ctxFrom(req), { case_id: p.case_id! })));
  route("GET", "/cases/:case_id", async (_r, p) => engine.getCase(p.case_id!));
  route("GET", "/cases/:case_id/history", async (_r, p) => engine.history(p.case_id!));
  route("POST", "/signals", async (req, _p, body) =>
    withEvent(await engine.shareSignal(ctxFrom(req), b({ nonce: randomBytes(16).toString("hex"), ...body }))));
  route("GET", "/signals/:fingerprint", async (req, p) => {
    const r = await engine.lookupSignal(ctxFrom(req), { fingerprint: p.fingerprint! });
    broadcast(r.event);
    return r;
  });
  route("POST", "/holds", async (req, _p, body) => withEvent(await engine.requestHold(ctxFrom(req), b(body))));
  route("GET", "/holds/:hold_id", async (_r, p) => engine.getHold(p.hold_id!));
  route("GET", "/holds", async (req) => {
    const msp = new URL(req.url ?? "/", "http://localhost").searchParams.get("msp") ?? "";
    if (!ORGS.has(msp)) throw new HttpError(400, "query ?msp=<org MSP> required");
    return engine.listHolds(msp);
  });
  route("POST", "/holds/:hold_id/ack", async (req, p, body) =>
    withEvent(await engine.ackHold(ctxFrom(req), b({ ...body, hold_id: p.hold_id }))));
  route("POST", "/holds/:hold_id/reject", async (req, p, body) =>
    withEvent(await engine.rejectHold(ctxFrom(req), b({ ...body, hold_id: p.hold_id }))));
  route("POST", "/holds/:hold_id/release", async (req, p) =>
    withEvent(await engine.approveRelease(ctxFrom(req), { hold_id: p.hold_id! })));
  route("POST", "/holds/:hold_id/expire", async (req, p) =>
    withEvent(await engine.expireHold(ctxFrom(req, true), { hold_id: p.hold_id! })));
  route("POST", "/holds/:hold_id/flag-missed", async (req, p) =>
    withEvent(await engine.flagMissedDeadline(ctxFrom(req, true), { hold_id: p.hold_id! })));

  const server = createServer(async (req, res) => {
    res.setHeader("Access-Control-Allow-Origin", cors);
    res.setHeader("Access-Control-Allow-Headers", "Content-Type, X-Org-Msp, X-Actor, X-Mock-Now");
    res.setHeader("Access-Control-Allow-Methods", "GET, POST, OPTIONS");
    if (req.method === "OPTIONS") {
      res.writeHead(204).end();
      return;
    }
    const url = new URL(req.url ?? "/", "http://localhost");
    if (req.method === "GET" && url.pathname === "/events") {
      res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-cache", Connection: "keep-alive" });
      res.write(": connected\n\n");
      for (const ev of recent) res.write(sseLine(ev));
      sse.add(res);
      req.on("close", () => sse.delete(res));
      return;
    }
    const match = routes
      .map((r) => ({ r, m: r.method === req.method ? r.re.exec(url.pathname) : null }))
      .find((x) => x.m);
    const send = (status: number, body: unknown) => {
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(JSON.stringify(body));
    };
    if (!match) return send(404, { error: "NOT_FOUND", message: `no route ${req.method} ${url.pathname}` });
    try {
      const params = Object.fromEntries(match.r.keys.map((k, i) => [k, decodeURIComponent(match.m![i + 1]!)]));
      const body = req.method === "POST" ? await readJson(req) : {};
      send(200, await match.r.fn(req, params, body));
    } catch (e) {
      if (e instanceof LedgerError) return send(STATUS[e.code] ?? 400, { error: e.code, message: e.message });
      if (e instanceof HttpError) return send(e.status, { error: "HTTP", message: e.message });
      send(500, { error: "INTERNAL", message: "internal error" });
      console.error(e);
    }
  });

  const runKeeper = async (now = new Date()): Promise<LedgerEvent[]> => {
    const out: LedgerEvent[] = [];
    for (const t of await engine.dueTimers(now)) {
      txSeq += 1;
      const ctx: TxCtx = { msp: "RegulatorMSP", actor: "keeper", now, txId: `keeper-${String(txSeq).padStart(8, "0")}` };
      try {
        const r = await engine[t.action](ctx, { hold_id: t.hold_id });
        broadcast(r.event);
        out.push(r.event);
      } catch (e) {
        if (!(e instanceof LedgerError)) throw e;
      }
    }
    return out;
  };
  let keeperBusy = false; // a Fabric keeper pass can outlast the interval
  const timer = opts.keeperIntervalMs
    ? setInterval(() => {
        if (keeperBusy) return;
        keeperBusy = true;
        runKeeper().catch((e) => console.error("keeper:", e)).finally(() => (keeperBusy = false));
      }, opts.keeperIntervalMs)
    : null;

  await new Promise<void>((resolve) => server.listen(opts.port ?? 7070, "127.0.0.1", resolve));
  const addr = server.address();
  const port = typeof addr === "object" && addr ? addr.port : opts.port ?? 7070;
  return {
    server,
    engine,
    url: `http://127.0.0.1:${port}`,
    runKeeper,
    close: async () => {
      if (timer) clearInterval(timer);
      for (const r of sse) r.end();
      await new Promise<void>((resolve) => server.close(() => resolve()));
      opts.ledger?.close?.();
    },
  };
}

// Run directly: node --experimental-strip-types ledger/gateway/src/server.ts [--fabric]
if (process.argv[1] && import.meta.filename === resolve(process.argv[1])) {
  const port = Number(process.env.LEDGER_PORT ?? 7070);
  if (process.argv.includes("--fabric") || process.env.LEDGER_IMPL === "fabric") {
    const cfg = process.env.FABRIC_CFG_DIR ?? resolve(import.meta.dirname, "../../network/_cfg");
    const ledger = new FabricLedger(cfg);
    const gw = await startGateway({ port, ledger, keeperIntervalMs: 15000, allowMockClock: false });
    console.log(`FraudLens ledger gateway (fabric) on ${gw.url}  profile=${cfg}`);
  } else {
    const file = process.env.MOCK_LEDGER_FILE ?? "../data/mock_ledger.json";
    const gw = await startGateway({ port, file, keeperIntervalMs: 5000 });
    console.log(`FraudLens ledger gateway (mock) on ${gw.url}  state=${file}`);
  }
}
