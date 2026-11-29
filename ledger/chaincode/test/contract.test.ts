// Runs the chaincode wrapper against an in-memory fake of the Fabric stub. Not a substitute for
// the Microfab run on D4, but it checks argument plumbing, transient data, events and SBE.
import { test } from "node:test";
import assert from "node:assert/strict";

import { FraudLensContract } from "../src/index.ts";

const H = (c: string) => c.repeat(64);

class FakeStub {
  state = new Map<string, Uint8Array>();
  priv = new Map<string, Map<string, Uint8Array>>();
  sbe = new Map<string, Uint8Array>();
  events: Array<{ name: string; payload: unknown }> = [];
  transientMap = new Map<string, Uint8Array>();
  txId = "tx-0";
  now = new Date();
  pvtQueried = false; // Fabric: no writes after a private-data range query in the same tx
  private writable() {
    if (this.pvtQueried) throw new Error("PUT_STATE failed: Transaction has already performed queries on pvt data. Writes are not allowed");
  }

  async getState(k: string) { return this.state.get(k) ?? new Uint8Array(); }
  async putState(k: string, v: Uint8Array) { this.writable(); this.state.set(k, v); }
  async *getStateByRange(s: string, e: string) {
    for (const k of [...this.state.keys()].sort()) if (k >= s && k < e) yield { key: k, value: this.state.get(k)! };
  }
  async getPrivateData(c: string, k: string) { return this.priv.get(c)?.get(k) ?? new Uint8Array(); }
  async putPrivateData(c: string, k: string, v: Uint8Array) {
    this.writable();
    if (!this.priv.has(c)) this.priv.set(c, new Map());
    this.priv.get(c)!.set(k, v);
  }
  async *getPrivateDataByRange(c: string, s: string, e: string) {
    this.pvtQueried = true;
    const m = this.priv.get(c) ?? new Map();
    for (const k of [...m.keys()].sort()) if (k >= s && k < e) yield { key: k, value: m.get(k)! };
  }
  async setStateValidationParameter(k: string, p: Uint8Array) { this.sbe.set(k, p); }
  setEvent(name: string, payload: Uint8Array) { this.events.push({ name, payload: JSON.parse(Buffer.from(payload).toString()) }); }
  getTransient() { return this.transientMap; }
  getTxID() { return this.txId; }
  getDateTimestamp() { return this.now; }
}

let tx = 0;
function ctxAs(stub: FakeStub, msp: string): any {
  stub.txId = `tx-${++tx}`;
  stub.transientMap = new Map();
  stub.pvtQueried = false;
  return { stub, clientIdentity: { getMSPID: () => msp } };
}

test("chaincode wrapper: case, signal via transient, hold with SBE, ack", async () => {
  const cc = new FraudLensContract();
  const stub = new FakeStub();
  const actor = "analyst:bankb-01";

  const opened = JSON.parse(await cc.OpenCase(ctxAs(stub, "BankBMSP"), JSON.stringify({ alert_ref_hash: H("a"), actor })));
  const caseId = opened.case.case_id;
  assert.equal(stub.events.at(-1)!.name, "CaseOpened");

  await cc.AnchorEvidence(ctxAs(stub, "BankBMSP"), JSON.stringify({ case_id: caseId, merkle_root: H("b"), manifest_hash: H("c"), leaf_count: 3, actor }));

  const c = ctxAs(stub, "BankAMSP");
  c.stub.transientMap.set("signal", Buffer.from(JSON.stringify({
    target_msp: "BankBMSP", fingerprint: H("e"), epoch: "2026-12", typology: "FANOUT", score_band: "high",
    nonce: "1".repeat(32), actor: "system:BankAMSP",
  })));
  await cc.ShareSignal(c);
  assert.equal(stub.priv.get("_implicit_org_BankBMSP")!.size, 1);
  assert.ok(!JSON.stringify(stub.events.at(-1)).includes(H("e")));
  const q = ctxAs(stub, "BankBMSP");
  q.stub.transientMap.set("query", Buffer.from(JSON.stringify({ fingerprint: H("e"), actor: "analyst:bankb-01" })));
  assert.equal(JSON.parse(await cc.LookupSignal(q)).signals.length, 1, "lookup reads, then writes its audit event");

  const iso = (min: number) => new Date(Date.now() + min * 60_000).toISOString().replace(/\.\d{3}Z$/, "Z");
  const held = JSON.parse(await cc.RequestHold(ctxAs(stub, "BankBMSP"), JSON.stringify({
    case_id: caseId, holding_msp: "CoopBankMSP", account_fingerprint: H("d"), amount_paise: 1000,
    expiry_at: iso(600), ack_deadline_at: iso(30), actor,
  })));
  const holdKey = `hold:${held.hold.hold_id}`;
  assert.ok(stub.sbe.has(holdKey), "state-based endorsement set on the hold key");

  await assert.rejects(cc.AckHold(ctxAs(stub, "BankBMSP"), JSON.stringify({ hold_id: held.hold.hold_id, actor })), /FORBIDDEN/);
  const acked = JSON.parse(await cc.AckHold(ctxAs(stub, "CoopBankMSP"), JSON.stringify({ hold_id: held.hold.hold_id, actor: "analyst:coop-01" })));
  assert.equal(acked.hold.state, "ACKED");

  const hist = JSON.parse(await cc.GetCaseHistory(ctxAs(stub, "RegulatorMSP"), caseId));
  assert.deepEqual(hist.map((e: any) => e.type), ["CaseOpened", "EvidenceAnchored", "HoldRequested", "HoldAcked"]);
});

test("chaincode wrapper rejects spoofed system actor and clock skew", async () => {
  const cc = new FraudLensContract();
  const stub = new FakeStub();
  await assert.rejects(cc.OpenCase(ctxAs(stub, "BankBMSP"), JSON.stringify({ alert_ref_hash: H("a"), actor: "system:BankAMSP" })), /FORBIDDEN/);
  stub.now = new Date(Date.now() - 10 * 60_000);
  await assert.rejects(cc.OpenCase(ctxAs(stub, "BankBMSP"), JSON.stringify({ alert_ref_hash: H("a"), actor: "analyst:x" })), /skew/);
});
