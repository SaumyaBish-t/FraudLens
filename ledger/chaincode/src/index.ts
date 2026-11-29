// FraudLens chaincode for Fabric 2.5 / DRUNIX. Thin wrapper: all rules live in shared/src/engine.ts,
// the same engine MockLedger runs. Fabric-specific parts:
//   - identity from the client certificate (MSP ID), time and id from the transaction
//   - signal fields arrive in the TRANSIENT map so fingerprints never appear in tx arguments
//   - private data in implicit org collections (_implicit_org_<MSP>)
//   - state-based endorsement: each hold key requires AND(requesting peer, holding peer)
//   - one chaincode event per transaction (Fabric keeps only the last setEvent)
//
// Build/deploy (D4): bundle with esbuild (format=cjs) into dist/index.cjs, then package as node chaincode.
import { Contract, type Context } from "fabric-contract-api";
import { KeyEndorsementPolicy } from "fabric-shim";

import { LedgerEngine, LedgerError, type KV, type TxCtx } from "../../shared/src/engine.ts";
import type { LedgerEvent, MspId } from "../../shared/src/contracts.ts";

const MAX_CLOCK_SKEW_MS = 5 * 60_000;
const RANGE_END = "~"; // all keys are ASCII below '~'

class FabricKV implements KV {
  ctx: Context;
  constructor(ctx: Context) {
    this.ctx = ctx;
  }
  async get(key: string) {
    const v = await this.ctx.stub.getState(key);
    return v && v.length ? Buffer.from(v).toString("utf8") : undefined;
  }
  async put(key: string, value: string) {
    await this.ctx.stub.putState(key, Buffer.from(value, "utf8"));
  }
  async range(prefix: string) {
    const out: string[] = [];
    for await (const r of this.ctx.stub.getStateByRange(prefix, prefix + RANGE_END)) out.push(Buffer.from(r.value).toString("utf8"));
    return out;
  }
  async getPrivate(collection: string, key: string) {
    const v = await this.ctx.stub.getPrivateData(collection, key);
    return v && v.length ? Buffer.from(v).toString("utf8") : undefined;
  }
  async putPrivate(collection: string, key: string, value: string) {
    await this.ctx.stub.putPrivateData(collection, key, Buffer.from(value, "utf8"));
  }
  async rangePrivate(collection: string, prefix: string) {
    const out: string[] = [];
    for await (const r of this.ctx.stub.getPrivateDataByRange(collection, prefix, prefix + RANGE_END)) {
      out.push(Buffer.from(r.value).toString("utf8"));
    }
    return out;
  }
}

function engineFor(ctx: Context): LedgerEngine {
  return new LedgerEngine(new FabricKV(ctx), {
    // Hold updates (ack, reject, release, expiry) must be endorsed by BOTH banks' peers.
    onHoldCreated: async (key, hold) => {
      const ep = new KeyEndorsementPolicy();
      ep.addOrgs("PEER", hold.requesting_msp, hold.holding_msp);
      await ctx.stub.setStateValidationParameter(key, ep.getPolicy());
    },
  });
}

function txCtx(ctx: Context, actor: unknown): TxCtx {
  const msp = ctx.clientIdentity.getMSPID() as MspId;
  const now = ctx.stub.getDateTimestamp();
  if (Math.abs(now.getTime() - Date.now()) > MAX_CLOCK_SKEW_MS) throw new Error("BAD_REQUEST: tx timestamp skew > 5 min");
  const a = typeof actor === "string" ? actor : "";
  // TODO(D4): take the analyst id from a certificate attribute instead of the request
  if (!/^(analyst:[\w.-]{1,64}|system:[A-Za-z]+MSP|keeper)$/.test(a)) throw new Error("BAD_REQUEST: bad actor");
  if (a.startsWith("system:") && a !== `system:${msp}`) throw new Error("FORBIDDEN: system actor must match org");
  return { msp, actor: a, now, txId: ctx.stub.getTxID() };
}

function parse(json: string): Record<string, unknown> {
  try {
    const v = JSON.parse(json);
    if (typeof v === "object" && v && !Array.isArray(v)) return v as Record<string, unknown>;
  } catch {
    /* fall through */
  }
  throw new Error("BAD_REQUEST: argument must be a JSON object");
}

function transient(ctx: Context, name: string): Record<string, unknown> {
  const raw = ctx.stub.getTransient().get(name);
  if (!raw) throw new Error(`BAD_REQUEST: transient field '${name}' required`);
  return parse(Buffer.from(raw).toString("utf8"));
}

async function run<T extends { event: LedgerEvent }>(ctx: Context, p: Promise<T>): Promise<string> {
  try {
    const r = await p;
    ctx.stub.setEvent(r.event.type, Buffer.from(JSON.stringify(r.event), "utf8"));
    // the event is also returned so the submitting gateway can push it to its SSE stream at once
    return JSON.stringify(r);
  } catch (e) {
    if (e instanceof LedgerError) throw new Error(`${e.code}: ${e.message}`);
    throw e;
  }
}

async function query(p: Promise<unknown>): Promise<string> {
  try {
    return JSON.stringify(await p);
  } catch (e) {
    if (e instanceof LedgerError) throw new Error(`${e.code}: ${e.message}`);
    throw e;
  }
}

export class FraudLensContract extends Contract {
  constructor() {
    super("fraudlens");
  }

  async OpenCase(ctx: Context, reqJson: string) {
    const r = parse(reqJson);
    return run(ctx, engineFor(ctx).openCase(txCtx(ctx, r.actor), r as never));
  }

  async AnchorEvidence(ctx: Context, reqJson: string) {
    const r = parse(reqJson);
    return run(ctx, engineFor(ctx).anchorEvidence(txCtx(ctx, r.actor), r as never));
  }

  async EscalateCase(ctx: Context, reqJson: string) {
    const r = parse(reqJson);
    return run(ctx, engineFor(ctx).escalateCase(txCtx(ctx, r.actor), r as never));
  }

  async CloseCase(ctx: Context, reqJson: string) {
    const r = parse(reqJson);
    return run(ctx, engineFor(ctx).closeCase(txCtx(ctx, r.actor), r as never));
  }

  /** Transient "signal": {target_msp, fingerprint, epoch, typology, score_band, nonce, actor}. */
  async ShareSignal(ctx: Context) {
    const r = transient(ctx, "signal");
    return run(ctx, engineFor(ctx).shareSignal(txCtx(ctx, r.actor), r as never));
  }

  /** Transient "query": {fingerprint, actor}. Submitted (not evaluated) so the lookup is on the record. */
  async LookupSignal(ctx: Context) {
    const r = transient(ctx, "query");
    return run(ctx, engineFor(ctx).lookupSignal(txCtx(ctx, r.actor), r as never));
  }

  async RequestHold(ctx: Context, reqJson: string) {
    const r = parse(reqJson);
    return run(ctx, engineFor(ctx).requestHold(txCtx(ctx, r.actor), r as never));
  }

  async AckHold(ctx: Context, reqJson: string) {
    const r = parse(reqJson);
    return run(ctx, engineFor(ctx).ackHold(txCtx(ctx, r.actor), r as never));
  }

  async RejectHold(ctx: Context, reqJson: string) {
    const r = parse(reqJson);
    return run(ctx, engineFor(ctx).rejectHold(txCtx(ctx, r.actor), r as never));
  }

  async ReleaseHold(ctx: Context, reqJson: string) {
    const r = parse(reqJson);
    return run(ctx, engineFor(ctx).approveRelease(txCtx(ctx, r.actor), r as never));
  }

  async ExpireHold(ctx: Context, reqJson: string) {
    const r = parse(reqJson);
    return run(ctx, engineFor(ctx).expireHold(txCtx(ctx, "keeper"), r as never));
  }

  async FlagMissedDeadline(ctx: Context, reqJson: string) {
    const r = parse(reqJson);
    return run(ctx, engineFor(ctx).flagMissedDeadline(txCtx(ctx, "keeper"), r as never));
  }

  async GetCase(ctx: Context, caseId: string) {
    return query(engineFor(ctx).getCase(caseId));
  }

  async GetHold(ctx: Context, holdId: string) {
    return query(engineFor(ctx).getHold(holdId));
  }

  async GetCaseHistory(ctx: Context, caseId: string) {
    return query(engineFor(ctx).history(caseId));
  }

  async ListHolds(ctx: Context, msp: string) {
    return query(engineFor(ctx).listHolds(msp));
  }

  /** Keeper work list at `nowIso`. Evaluated, never submitted. */
  async DueTimers(ctx: Context, nowIso: string) {
    const now = new Date(nowIso);
    if (Number.isNaN(now.getTime())) throw new Error("BAD_REQUEST: now must be ISO 8601");
    return query(engineFor(ctx).dueTimers(now));
  }
}

export const contracts = [FraudLensContract];
