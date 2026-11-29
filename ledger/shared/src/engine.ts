// Ledger business logic shared by MockLedger (gateway) and the Fabric chaincode.
// Storage is abstracted behind KV so the exact same rules run in both places.
// Rules come from contracts/state_machine.json; this file only adds input validation,
// time checks and the "who may call" checks.
import { createHash } from "node:crypto";

import {
  BANK_IDS,
  ID_PATTERNS,
  TYPOLOGIES,
  type Actor,
  type CaseState,
  type EvidenceAnchor,
  type HoldRequest,
  type HoldState,
  type LedgerCase,
  type LedgerEvent,
  type LedgerEventType,
  type MspId,
  type ScoreBand,
  type Signal,
  type Typology,
} from "./contracts.ts";
import { findTransition, type Who } from "./stateMachine.ts";

export interface KV {
  get(key: string): Promise<string | undefined>;
  put(key: string, value: string): Promise<void>;
  /** All values whose key starts with prefix, ordered by key. */
  range(prefix: string): Promise<string[]>;
  getPrivate(collection: string, key: string): Promise<string | undefined>;
  putPrivate(collection: string, key: string, value: string): Promise<void>;
  rangePrivate(collection: string, prefix: string): Promise<string[]>;
}

/** Per-transaction context. In Fabric: client MSP, tx timestamp and tx id. */
export interface TxCtx {
  msp: MspId;
  actor: Actor;
  now: Date;
  txId: string;
}

/** Optional hooks the chaincode uses for Fabric-only features (state-based endorsement). */
export interface EngineHooks {
  onHoldCreated?(holdKey: string, hold: HoldRequest): Promise<void>;
}

export type LedgerErrorCode = "BAD_REQUEST" | "FORBIDDEN" | "NOT_FOUND" | "BAD_STATE";

export class LedgerError extends Error {
  code: LedgerErrorCode;
  constructor(code: LedgerErrorCode, message: string) {
    super(message);
    this.code = code;
    this.name = "LedgerError";
  }
}

const BANK_MSPS = new Set<string>(BANK_IDS.map((b) => `${b}MSP`));
const SCORE_BANDS = new Set<string>(["low", "medium", "high"]);
const TYPOLOGY_SET = new Set<string>(TYPOLOGIES);
/**
 * One private key per (fingerprint, source bank, typology): the latest signal wins. Lookups use point
 * reads over this fixed key set because Fabric forbids writes in a transaction after a private-data
 * range query, and LookupSignal must write its audit event.
 */
const signalKey = (fingerprint: string, sourceMsp: string, typology: string) => `sig:${fingerprint}:${sourceMsp}:${typology}`;

export const implicitCollection = (msp: string) => `_implicit_org_${msp}`;
export const caseKey = (id: string) => `case:${id}`;
export const holdKey = (id: string) => `hold:${id}`;

function bad(msg: string): never {
  throw new LedgerError("BAD_REQUEST", msg);
}

function need(cond: unknown, msg: string): asserts cond {
  if (!cond) bad(msg);
}

function iso(d: Date): string {
  return d.toISOString().replace(/\.\d{3}Z$/, "Z");
}

function parseIso(s: unknown, field: string): Date {
  need(typeof s === "string" && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$/.test(s), `${field} must be ISO 8601 UTC`);
  return new Date(s as string);
}

export class LedgerEngine {
  kv: KV;
  hooks: EngineHooks;

  constructor(kv: KV, hooks: EngineHooks = {}) {
    this.kv = kv;
    this.hooks = hooks;
  }

  // ---------------------------------------------------------------- helpers

  private id(prefix: string, ctx: TxCtx, salt: string): string {
    return prefix + createHash("sha256").update(`${ctx.txId}:${salt}`).digest("hex").slice(0, 12);
  }

  private async load<T>(key: string, what: string): Promise<T> {
    const raw = await this.kv.get(key);
    if (raw === undefined) throw new LedgerError("NOT_FOUND", `${what} not found`);
    return JSON.parse(raw) as T;
  }

  private async save(key: string, value: unknown): Promise<void> {
    await this.kv.put(key, JSON.stringify(value));
  }

  private requireBank(ctx: TxCtx): void {
    if (!BANK_MSPS.has(ctx.msp)) throw new LedgerError("FORBIDDEN", `${ctx.msp} is not a participating bank`);
  }

  private authorize(who: Who, ctx: TxCtx, roles: { opener?: string; requester?: string; holder?: string }): void {
    const ok =
      who === "keeper" ||
      (who === "any_bank" && BANK_MSPS.has(ctx.msp)) ||
      (who === "opener" && ctx.msp === roles.opener) ||
      (who === "requester" && ctx.msp === roles.requester) ||
      (who === "holder" && ctx.msp === roles.holder) ||
      (who === "both" && (ctx.msp === roles.requester || ctx.msp === roles.holder));
    if (!ok) throw new LedgerError("FORBIDDEN", `${ctx.msp} may not do this (needs ${who})`);
  }

  private step(kind: "case" | "hold", from: string, fn: string, ctx: TxCtx, roles: Parameters<LedgerEngine["authorize"]>[2]): string {
    const t = findTransition(kind, from, fn);
    if (!t) throw new LedgerError("BAD_STATE", `${fn} is not allowed when ${kind} is ${from}`);
    this.authorize(t.by, ctx, roles);
    return t.to;
  }

  private async emit(ctx: TxCtx, type: LedgerEventType, caseId: string | null, holdId: string | null,
                     payload: Record<string, unknown>): Promise<LedgerEvent> {
    const ev: LedgerEvent = {
      event_id: this.id("E-", ctx, type),
      type,
      tx_id: ctx.txId,
      msp: ctx.msp,
      actor: ctx.actor,
      ts: iso(ctx.now),
      case_id: caseId,
      hold_id: holdId,
      payload,
    };
    const scope = caseId ?? "_global";
    // key sorts by millisecond time, then tx id: history comes back in order
    await this.kv.put(`evt:${scope}:${ctx.now.toISOString()}:${ctx.txId}:${type}`, JSON.stringify(ev));
    return ev;
  }

  private async touchCase(c: LedgerCase, state: CaseState, ctx: TxCtx): Promise<LedgerCase> {
    const next = { ...c, state, updated_at: iso(ctx.now) };
    await this.save(caseKey(c.case_id), next);
    return next;
  }

  // ---------------------------------------------------------------- cases

  async openCase(ctx: TxCtx, req: { alert_ref_hash: string }): Promise<{ case: LedgerCase; event: LedgerEvent }> {
    this.requireBank(ctx);
    need(ID_PATTERNS.sha256.test(req.alert_ref_hash ?? ""), "alert_ref_hash must be sha256 hex");
    const c: LedgerCase = {
      case_id: this.id("LC-", ctx, "case"),
      opened_by: ctx.msp,
      alert_ref_hash: req.alert_ref_hash,
      state: "OPENED",
      created_at: iso(ctx.now),
      updated_at: iso(ctx.now),
      hold_ids: [],
    };
    await this.save(caseKey(c.case_id), c);
    return { case: c, event: await this.emit(ctx, "CaseOpened", c.case_id, null, { alert_ref_hash: c.alert_ref_hash }) };
  }

  async anchorEvidence(ctx: TxCtx, req: { case_id: string; merkle_root: string; manifest_hash: string; leaf_count: number }) {
    const c = await this.load<LedgerCase>(caseKey(req.case_id), `case ${req.case_id}`);
    need(ID_PATTERNS.sha256.test(req.merkle_root ?? ""), "merkle_root must be sha256 hex");
    need(ID_PATTERNS.sha256.test(req.manifest_hash ?? ""), "manifest_hash must be sha256 hex");
    need(Number.isSafeInteger(req.leaf_count) && req.leaf_count >= 1, "leaf_count must be a positive integer");
    const to = this.step("case", c.state, "AnchorEvidence", ctx, { opener: c.opened_by }) as CaseState;
    const anchor: EvidenceAnchor = {
      case_id: c.case_id,
      merkle_root: req.merkle_root,
      manifest_hash: req.manifest_hash,
      leaf_count: req.leaf_count,
      anchored_by: ctx.msp,
      actor: ctx.actor,
      ts: iso(ctx.now),
    };
    await this.kv.put(`anchor:${c.case_id}:${anchor.ts}:${ctx.txId}`, JSON.stringify(anchor));
    await this.touchCase(c, to, ctx);
    const event = await this.emit(ctx, "EvidenceAnchored", c.case_id, null, {
      merkle_root: anchor.merkle_root,
      manifest_hash: anchor.manifest_hash,
      leaf_count: anchor.leaf_count,
    });
    return { anchor, event };
  }

  async escalateCase(ctx: TxCtx, req: { case_id: string; reason: string }) {
    const c = await this.load<LedgerCase>(caseKey(req.case_id), `case ${req.case_id}`);
    need(typeof req.reason === "string" && req.reason.length > 0 && req.reason.length <= 300, "reason (1-300 chars) required");
    const to = this.step("case", c.state, "EscalateCase", ctx, { opener: c.opened_by }) as CaseState;
    const next = await this.touchCase(c, to, ctx);
    return { case: next, event: await this.emit(ctx, "CaseEscalated", c.case_id, null, { reason: req.reason }) };
  }

  async closeCase(ctx: TxCtx, req: { case_id: string }) {
    const c = await this.load<LedgerCase>(caseKey(req.case_id), `case ${req.case_id}`);
    const to = this.step("case", c.state, "CloseCase", ctx, { opener: c.opened_by }) as CaseState;
    const next = await this.touchCase(c, to, ctx);
    return { case: next, event: await this.emit(ctx, "CaseClosed", c.case_id, null, {}) };
  }

  // ---------------------------------------------------------------- signals (private data)

  async shareSignal(ctx: TxCtx, req: { target_msp: MspId; fingerprint: string; epoch: string; typology: Typology;
                                       score_band: ScoreBand; nonce: string; actor_kind?: "analyst" | "system" }) {
    this.requireBank(ctx);
    need(BANK_MSPS.has(req.target_msp) && req.target_msp !== ctx.msp, "target_msp must be another bank");
    need(ID_PATTERNS.sha256.test(req.fingerprint ?? ""), "fingerprint must be sha256 hex");
    need(ID_PATTERNS.epoch.test(req.epoch ?? ""), "epoch must be YYYY-MM");
    need(TYPOLOGY_SET.has(req.typology), "unknown typology");
    need(SCORE_BANDS.has(req.score_band), "score_band must be low|medium|high");
    need(ID_PATTERNS.nonce.test(req.nonce ?? ""), "nonce must be 16 random bytes as hex (client-generated)");
    const sig: Signal = {
      signal_id: this.id("S-", ctx, "signal"),
      fingerprint: req.fingerprint,
      epoch: req.epoch,
      typology: req.typology,
      score_band: req.score_band,
      source_msp: ctx.msp,
      target_msp: req.target_msp,
      actor: ctx.actor,
      nonce: req.nonce,
      ts: iso(ctx.now),
    };
    await this.kv.putPrivate(implicitCollection(req.target_msp), signalKey(sig.fingerprint, ctx.msp, sig.typology), JSON.stringify(sig));
    // public event carries no fingerprint and no customer data
    const event = await this.emit(ctx, "SignalShared", null, null, {
      signal_id: sig.signal_id,
      target_msp: sig.target_msp,
      typology: sig.typology,
      score_band: sig.score_band,
      auto: ctx.actor.startsWith("system:"),
    });
    return { signal_id: sig.signal_id, event };
  }

  async lookupSignal(ctx: TxCtx, req: { fingerprint: string }) {
    this.requireBank(ctx);
    need(ID_PATTERNS.sha256.test(req.fingerprint ?? ""), "fingerprint must be sha256 hex");
    const coll = implicitCollection(ctx.msp);
    const signals: Signal[] = [];
    for (const source of BANK_MSPS) {
      if (source === ctx.msp) continue;
      for (const t of TYPOLOGIES) {
        const raw = await this.kv.getPrivate(coll, signalKey(req.fingerprint, source, t));
        if (raw) signals.push(JSON.parse(raw) as Signal);
      }
    }
    signals.sort((a, b) => (a.ts < b.ts ? -1 : a.ts > b.ts ? 1 : a.signal_id < b.signal_id ? -1 : 1));
    const event = await this.emit(ctx, "SignalLookedUp", null, null, {
      fingerprint_prefix: req.fingerprint.slice(0, 8),
      matches: signals.length,
    });
    return { signals, event };
  }

  // ---------------------------------------------------------------- holds

  async requestHold(ctx: TxCtx, req: { case_id: string; holding_msp: MspId; account_fingerprint: string; amount_paise: number;
                                       expiry_at: string; ack_deadline_at: string }) {
    const c = await this.load<LedgerCase>(caseKey(req.case_id), `case ${req.case_id}`);
    need(BANK_MSPS.has(req.holding_msp) && req.holding_msp !== ctx.msp, "holding_msp must be another bank");
    need(ID_PATTERNS.sha256.test(req.account_fingerprint ?? ""), "account_fingerprint must be sha256 hex");
    need(Number.isSafeInteger(req.amount_paise) && req.amount_paise > 0, "amount_paise must be a positive integer");
    const expiry = parseIso(req.expiry_at, "expiry_at");
    const deadline = parseIso(req.ack_deadline_at, "ack_deadline_at");
    need(deadline > ctx.now, "ack_deadline_at must be in the future");
    need(expiry > deadline, "expiry_at must be after ack_deadline_at");
    const to = this.step("case", c.state, "RequestHold", ctx, { opener: c.opened_by }) as CaseState;
    const hold: HoldRequest = {
      hold_id: this.id("H-", ctx, "hold"),
      case_id: c.case_id,
      requesting_msp: ctx.msp,
      holding_msp: req.holding_msp,
      account_fingerprint: req.account_fingerprint,
      amount_paise: req.amount_paise,
      held_amount_paise: null,
      expiry_at: iso(expiry),
      ack_deadline_at: iso(deadline),
      state: "REQUESTED",
      reason: null,
      release_approvals: [],
    };
    await this.save(holdKey(hold.hold_id), hold);
    await this.hooks.onHoldCreated?.(holdKey(hold.hold_id), hold);
    await this.save(caseKey(c.case_id), { ...c, state: to, updated_at: iso(ctx.now), hold_ids: [...c.hold_ids, hold.hold_id] });
    const event = await this.emit(ctx, "HoldRequested", c.case_id, hold.hold_id, {
      holding_msp: hold.holding_msp,
      amount_paise: hold.amount_paise,
      ack_deadline_at: hold.ack_deadline_at,
      expiry_at: hold.expiry_at,
    });
    return { hold, event };
  }

  private async holdStep(ctx: TxCtx, holdId: string, fn: string) {
    const h = await this.load<HoldRequest>(holdKey(holdId), `hold ${holdId}`);
    const to = this.step("hold", h.state, fn, ctx, { requester: h.requesting_msp, holder: h.holding_msp }) as HoldState;
    return { h, to };
  }

  async ackHold(ctx: TxCtx, req: { hold_id: string; held_amount_paise?: number }) {
    const { h, to } = await this.holdStep(ctx, req.hold_id, "AckHold");
    if (ctx.now >= new Date(h.expiry_at)) throw new LedgerError("BAD_STATE", "hold already past expiry");
    const held = req.held_amount_paise ?? h.amount_paise;
    need(Number.isSafeInteger(held) && held > 0 && held <= h.amount_paise,
         "held_amount_paise must be a positive integer no larger than the requested amount");
    const next: HoldRequest = { ...h, state: to, held_amount_paise: held };
    await this.save(holdKey(h.hold_id), next);
    const late = h.state === "DEADLINE_MISSED";
    return { hold: next, event: await this.emit(ctx, "HoldAcked", h.case_id, h.hold_id, {
      late, held_amount_paise: held, requested_paise: h.amount_paise }) };
  }

  async rejectHold(ctx: TxCtx, req: { hold_id: string; reason: string }) {
    need(typeof req.reason === "string" && req.reason.length > 0 && req.reason.length <= 300, "reason (1-300 chars) required");
    const { h, to } = await this.holdStep(ctx, req.hold_id, "RejectHold");
    const next: HoldRequest = { ...h, state: to, reason: req.reason };
    await this.save(holdKey(h.hold_id), next);
    return { hold: next, event: await this.emit(ctx, "HoldRejected", h.case_id, h.hold_id, { reason: req.reason }) };
  }

  async approveRelease(ctx: TxCtx, req: { hold_id: string }) {
    const { h, to } = await this.holdStep(ctx, req.hold_id, "ReleaseHold");
    if (h.release_approvals.includes(ctx.msp)) throw new LedgerError("BAD_STATE", `${ctx.msp} already approved release`);
    const approvals = [...h.release_approvals, ctx.msp];
    const both = approvals.includes(h.requesting_msp) && approvals.includes(h.holding_msp);
    const next: HoldRequest = { ...h, release_approvals: approvals, state: both ? to : h.state };
    await this.save(holdKey(h.hold_id), next);
    const event = await this.emit(ctx, both ? "HoldReleased" : "HoldReleaseApproved", h.case_id, h.hold_id, {
      approvals,
    });
    return { hold: next, event };
  }

  async expireHold(ctx: TxCtx, req: { hold_id: string }) {
    const { h, to } = await this.holdStep(ctx, req.hold_id, "ExpireHold");
    if (ctx.now < new Date(h.expiry_at)) throw new LedgerError("BAD_STATE", "hold has not reached expiry");
    const next: HoldRequest = { ...h, state: to };
    await this.save(holdKey(h.hold_id), next);
    return { hold: next, event: await this.emit(ctx, "HoldExpired", h.case_id, h.hold_id, {}) };
  }

  async flagMissedDeadline(ctx: TxCtx, req: { hold_id: string }) {
    const { h, to } = await this.holdStep(ctx, req.hold_id, "FlagMissedDeadline");
    if (ctx.now <= new Date(h.ack_deadline_at)) throw new LedgerError("BAD_STATE", "ack deadline has not passed");
    const next: HoldRequest = { ...h, state: to };
    await this.save(holdKey(h.hold_id), next);
    const c = await this.load<LedgerCase>(caseKey(h.case_id), `case ${h.case_id}`);
    const caseTo = findTransition("case", c.state, "FlagMissedDeadline");
    if (caseTo) await this.touchCase(c, caseTo.to as CaseState, ctx);
    return {
      hold: next,
      event: await this.emit(ctx, "HoldDeadlineMissed", h.case_id, h.hold_id, { case_state: caseTo?.to ?? c.state }),
    };
  }

  // ---------------------------------------------------------------- reads

  async getCase(case_id: string) {
    const c = await this.load<LedgerCase>(caseKey(case_id), `case ${case_id}`);
    const holds: HoldRequest[] = [];
    for (const id of c.hold_ids) holds.push(await this.load<HoldRequest>(holdKey(id), `hold ${id}`));
    const anchors = (await this.kv.range(`anchor:${case_id}:`)).map((r) => JSON.parse(r) as EvidenceAnchor);
    return { case: c, holds, anchors };
  }

  async getHold(hold_id: string): Promise<HoldRequest> {
    return this.load<HoldRequest>(holdKey(hold_id), `hold ${hold_id}`);
  }

  async history(case_id: string): Promise<LedgerEvent[]> {
    await this.load<LedgerCase>(caseKey(case_id), `case ${case_id}`);
    return (await this.kv.range(`evt:${case_id}:`)).map((r) => JSON.parse(r) as LedgerEvent);
  }

  /** Holds where ``msp`` is the requesting or the holding bank (newest first). */
  async listHolds(msp: string): Promise<HoldRequest[]> {
    const all = (await this.kv.range("hold:")).map((r) => JSON.parse(r) as HoldRequest);
    return all.filter((h) => h.requesting_msp === msp || h.holding_msp === msp).reverse();
  }

  /** Holds the keeper must act on at ``now``. */
  async dueTimers(now: Date): Promise<Array<{ hold_id: string; action: "flagMissedDeadline" | "expireHold" }>> {
    const out: Array<{ hold_id: string; action: "flagMissedDeadline" | "expireHold" }> = [];
    for (const raw of await this.kv.range("hold:")) {
      const h = JSON.parse(raw) as HoldRequest;
      if (h.state === "REQUESTED" && now > new Date(h.ack_deadline_at)) out.push({ hold_id: h.hold_id, action: "flagMissedDeadline" });
      if (h.state === "ACKED" && now >= new Date(h.expiry_at)) out.push({ hold_id: h.hold_id, action: "expireHold" });
    }
    return out;
  }
}
