import { test } from "node:test";
import assert from "node:assert/strict";

import { LedgerEngine, LedgerError, implicitCollection, type TxCtx } from "../src/engine.ts";
import { MemoryKV } from "../src/memoryKv.ts";
import type { MspId } from "../src/contracts.ts";

const H = (c: string) => c.repeat(64);
const T0 = new Date("2026-12-01T10:05:00Z");
let n = 0;
const ctx = (msp: MspId, now = T0, actor = `analyst:${msp.toLowerCase()}-01`): TxCtx => ({ msp, actor, now, txId: `tx-${++n}` });
const at = (min: number) => new Date(T0.getTime() + min * 60_000);
const isoAt = (min: number) => at(min).toISOString().replace(/\.\d{3}Z$/, "Z");

async function setup() {
  const kv = new MemoryKV();
  const created: string[] = [];
  const eng = new LedgerEngine(kv, { onHoldCreated: async (key) => void created.push(key) });
  const { case: c } = await eng.openCase(ctx("BankBMSP"), { alert_ref_hash: H("a") });
  await eng.anchorEvidence(ctx("BankBMSP"), { case_id: c.case_id, merkle_root: H("b"), manifest_hash: H("c"), leaf_count: 6 });
  const { hold } = await eng.requestHold(ctx("BankBMSP"), {
    case_id: c.case_id, holding_msp: "CoopBankMSP", account_fingerprint: H("d"), amount_paise: 527_272_727,
    expiry_at: isoAt(60 * 24 * 30), ack_deadline_at: isoAt(30),
  });
  return { kv, eng, c, hold, created };
}

async function rejects(p: Promise<unknown>, code: string) {
  await assert.rejects(p, (e: unknown) => e instanceof LedgerError && e.code === code);
}

test("happy path: open -> anchor -> hold -> ack -> dual release", async () => {
  const { eng, c, hold, created } = await setup();
  assert.equal(created.length, 1, "SBE hook called once on hold creation");
  assert.equal((await eng.getCase(c.case_id)).case.state, "HOLDS_ACTIVE");
  await rejects(eng.ackHold(ctx("BankBMSP"), { hold_id: hold.hold_id }), "FORBIDDEN"); // only the holder acks
  await rejects(eng.ackHold(ctx("CoopBankMSP", at(5)), { hold_id: hold.hold_id, held_amount_paise: 527_272_728 }), "BAD_REQUEST");
  const acked = await eng.ackHold(ctx("CoopBankMSP", at(5)), { hold_id: hold.hold_id, held_amount_paise: 342_799_973 });
  assert.equal(acked.hold.state, "ACKED");
  assert.equal(acked.hold.held_amount_paise, 342_799_973);
  assert.equal(acked.event.payload.requested_paise, 527_272_727);
  const r1 = await eng.approveRelease(ctx("BankBMSP", at(60)), { hold_id: hold.hold_id });
  assert.equal(r1.hold.state, "ACKED");
  assert.equal(r1.event.type, "HoldReleaseApproved");
  await rejects(eng.approveRelease(ctx("BankBMSP", at(61)), { hold_id: hold.hold_id }), "BAD_STATE"); // no double vote
  await rejects(eng.approveRelease(ctx("BankAMSP", at(61)), { hold_id: hold.hold_id }), "FORBIDDEN");
  const r2 = await eng.approveRelease(ctx("CoopBankMSP", at(62)), { hold_id: hold.hold_id });
  assert.equal(r2.hold.state, "RELEASED");
  assert.equal(r2.event.type, "HoldReleased");
  const types = (await eng.history(c.case_id)).map((e) => e.type);
  assert.deepEqual(types, ["CaseOpened", "EvidenceAnchored", "HoldRequested", "HoldAcked", "HoldReleaseApproved", "HoldReleased"]);
});

test("hold needs anchored evidence and sane inputs", async () => {
  const eng = new LedgerEngine(new MemoryKV());
  const { case: c } = await eng.openCase(ctx("BankBMSP"), { alert_ref_hash: H("a") });
  const req = { case_id: c.case_id, holding_msp: "CoopBankMSP" as MspId, account_fingerprint: H("d"), amount_paise: 100,
                expiry_at: isoAt(600), ack_deadline_at: isoAt(30) };
  await rejects(eng.requestHold(ctx("BankBMSP"), req), "BAD_STATE");
  await eng.anchorEvidence(ctx("BankBMSP"), { case_id: c.case_id, merkle_root: H("b"), manifest_hash: H("c"), leaf_count: 1 });
  await rejects(eng.requestHold(ctx("BankBMSP"), { ...req, amount_paise: 1.5 }), "BAD_REQUEST");
  await rejects(eng.requestHold(ctx("BankBMSP"), { ...req, holding_msp: "BankBMSP" }), "BAD_REQUEST");
  await rejects(eng.requestHold(ctx("BankBMSP"), { ...req, ack_deadline_at: isoAt(-1) }), "BAD_REQUEST");
  await rejects(eng.requestHold(ctx("BankBMSP"), { ...req, expiry_at: isoAt(10) }), "BAD_REQUEST");
  await rejects(eng.requestHold(ctx("BankAMSP"), req), "FORBIDDEN"); // EVIDENCE_ANCHORED -> HOLDS_ACTIVE is opener-only
  await rejects(eng.openCase(ctx("RegulatorMSP"), { alert_ref_hash: H("a") }), "FORBIDDEN");
});

test("keeper: missed deadline escalates the case; late ack still allowed", async () => {
  const { eng, c, hold } = await setup();
  await rejects(eng.flagMissedDeadline(ctx("RegulatorMSP", at(10), "keeper"), { hold_id: hold.hold_id }), "BAD_STATE");
  assert.deepEqual(await eng.dueTimers(at(10)), []);
  assert.deepEqual(await eng.dueTimers(at(31)), [{ hold_id: hold.hold_id, action: "flagMissedDeadline" }]);
  const r = await eng.flagMissedDeadline(ctx("RegulatorMSP", at(31), "keeper"), { hold_id: hold.hold_id });
  assert.equal(r.hold.state, "DEADLINE_MISSED");
  assert.equal((await eng.getCase(c.case_id)).case.state, "ESCALATED");
  const late = await eng.ackHold(ctx("CoopBankMSP", at(40)), { hold_id: hold.hold_id });
  assert.equal(late.hold.state, "ACKED");
  assert.equal(late.event.payload.late, true);
});

test("keeper: expiry only after expiry_at", async () => {
  const { eng, hold } = await setup();
  await eng.ackHold(ctx("CoopBankMSP", at(5)), { hold_id: hold.hold_id });
  await rejects(eng.expireHold(ctx("RegulatorMSP", at(100), "keeper"), { hold_id: hold.hold_id }), "BAD_STATE");
  const r = await eng.expireHold(ctx("RegulatorMSP", at(60 * 24 * 30), "keeper"), { hold_id: hold.hold_id });
  assert.equal(r.hold.state, "EXPIRED");
  await rejects(eng.ackHold(ctx("CoopBankMSP", at(60 * 24 * 31)), { hold_id: hold.hold_id }), "BAD_STATE");
});

test("reject needs a reason and is terminal", async () => {
  const { eng, hold } = await setup();
  await rejects(eng.rejectHold(ctx("CoopBankMSP"), { hold_id: hold.hold_id, reason: "" }), "BAD_REQUEST");
  const r = await eng.rejectHold(ctx("CoopBankMSP"), { hold_id: hold.hold_id, reason: "account already closed" });
  assert.equal(r.hold.state, "REJECTED");
  await rejects(eng.ackHold(ctx("CoopBankMSP"), { hold_id: hold.hold_id }), "BAD_STATE");
});

test("signals go to the target's implicit collection; public event has no fingerprint", async () => {
  const kv = new MemoryKV();
  const eng = new LedgerEngine(kv);
  const fp = H("e");
  const base = { target_msp: "BankBMSP" as MspId, fingerprint: fp, epoch: "2026-12", typology: "FANOUT" as const,
                 score_band: "high" as const, nonce: "0".repeat(32) };
  const s = await eng.shareSignal(ctx("BankAMSP", T0, "system:BankAMSP"), base);
  assert.equal(s.event.payload.auto, true);
  assert.ok(!JSON.stringify(s.event).includes(fp), "fingerprint must not appear in the public event");
  assert.equal((await kv.rangePrivate(implicitCollection("BankBMSP"), "sig:")).length, 1);
  assert.equal((await kv.rangePrivate(implicitCollection("BankAMSP"), "sig:")).length, 0);
  const seen = await eng.lookupSignal(ctx("BankBMSP"), { fingerprint: fp });
  assert.equal(seen.signals.length, 1);
  assert.equal(seen.event.type, "SignalLookedUp");
  assert.equal((await eng.lookupSignal(ctx("CoopBankMSP"), { fingerprint: fp })).signals.length, 0);
  await rejects(eng.shareSignal(ctx("BankAMSP"), { ...base, nonce: "" }), "BAD_REQUEST");
  await rejects(eng.shareSignal(ctx("BankAMSP"), { ...base, target_msp: "BankAMSP" }), "BAD_REQUEST");
  await rejects(eng.shareSignal(ctx("BankAMSP"), { ...base, typology: "NOPE" as never }), "BAD_REQUEST");
});

test("ids are deterministic per tx id (endorsers agree)", async () => {
  const a = new LedgerEngine(new MemoryKV());
  const b = new LedgerEngine(new MemoryKV());
  const c1 = { msp: "BankBMSP" as MspId, actor: "analyst:x", now: T0, txId: "same-tx" };
  const r1 = await a.openCase(c1, { alert_ref_hash: H("a") });
  const r2 = await b.openCase({ ...c1 }, { alert_ref_hash: H("a") });
  assert.equal(r1.case.case_id, r2.case.case_id);
  assert.match(r1.case.case_id, /^LC-[0-9a-f]{12}$/);
});
