import { after, before, test } from "node:test";
import assert from "node:assert/strict";

import { startGateway, type Gateway } from "../src/server.ts";

let gw: Gateway;
const H = (c: string) => c.repeat(64);

before(async () => {
  gw = await startGateway({ port: 0, file: null, keeperIntervalMs: 0 });
});
after(async () => {
  await gw.close();
});

async function call(method: string, path: string, msp: string | null, body?: unknown, extra: Record<string, string> = {}) {
  const headers: Record<string, string> = { "Content-Type": "application/json", ...extra };
  if (msp) {
    headers["X-Org-Msp"] = msp;
    headers["X-Actor"] = extra["X-Actor"] ?? `analyst:${msp.toLowerCase()}-01`;
  }
  const res = await fetch(gw.url + path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  return { status: res.status, json: (await res.json()) as any };
}

test("health", async () => {
  const r = await call("GET", "/health", null);
  assert.equal(r.status, 200);
  assert.equal(r.json.impl, "mock");
});

test("identity headers are required and validated", async () => {
  assert.equal((await call("POST", "/cases", null, { alert_ref_hash: H("a") })).status, 401);
  assert.equal((await call("POST", "/cases", "EvilMSP", { alert_ref_hash: H("a") })).status, 401);
  const spoof = await call("POST", "/cases", "BankBMSP", { alert_ref_hash: H("a") }, { "X-Actor": "system:BankAMSP" });
  assert.equal(spoof.status, 403);
});

test("end-to-end demo flow over HTTP with SSE events", async () => {
  const events: string[] = [];
  const ctl = new AbortController();
  const stream = fetch(gw.url + "/events", { signal: ctl.signal }).then(async (res) => {
    const reader = res.body!.getReader();
    const dec = new TextDecoder();
    try {
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        for (const m of dec.decode(value).matchAll(/^event: (\w+)$/gm)) events.push(m[1]!);
      }
    } catch {
      /* aborted */
    }
  });
  await new Promise((r) => setTimeout(r, 50));

  // BankA auto-signals BankB (nonce added by the gateway)
  const sig = await call("POST", "/signals", "BankAMSP",
    { target_msp: "BankBMSP", fingerprint: H("f"), epoch: "2026-12", typology: "FANOUT", score_band: "high" },
    { "X-Actor": "system:BankAMSP" });
  assert.equal(sig.status, 200, JSON.stringify(sig.json));
  const look = await call("GET", `/signals/${H("f")}`, "BankBMSP");
  assert.equal(look.json.signals.length, 1);
  assert.match(look.json.signals[0].nonce, /^[0-9a-f]{32}$/);

  const opened = await call("POST", "/cases", "BankBMSP", { alert_ref_hash: H("a") });
  const caseId = opened.json.case.case_id;
  assert.equal((await call("POST", `/cases/${caseId}/evidence`, "BankBMSP",
    { merkle_root: H("b"), manifest_hash: H("c"), leaf_count: 6 })).status, 200);
  const now = new Date();
  const iso = (min: number) => new Date(now.getTime() + min * 60_000).toISOString().replace(/\.\d{3}Z$/, "Z");
  const hold = await call("POST", "/holds", "BankBMSP", {
    case_id: caseId, holding_msp: "CoopBankMSP", account_fingerprint: H("d"), amount_paise: 527272727,
    expiry_at: iso(60 * 24 * 30), ack_deadline_at: iso(30),
  });
  assert.equal(hold.status, 200, JSON.stringify(hold.json));
  const holdId = hold.json.hold.hold_id;

  const wrong = await call("POST", `/holds/${holdId}/ack`, "BankBMSP");
  assert.equal(wrong.status, 403);
  assert.equal(wrong.json.error, "FORBIDDEN");
  assert.equal((await call("POST", `/holds/${holdId}/ack`, "CoopBankMSP")).json.hold.state, "ACKED");

  const hist = await call("GET", `/cases/${caseId}/history`, null);
  assert.deepEqual(hist.json.map((e: any) => e.type), ["CaseOpened", "EvidenceAnchored", "HoldRequested", "HoldAcked"]);
  const inbox = await call("GET", "/holds?msp=CoopBankMSP", null);
  assert.ok(inbox.json.some((h: any) => h.hold_id === holdId));
  assert.equal((await call("GET", "/holds?msp=Nope", null)).status, 400);
  const full = await call("GET", `/cases/${caseId}`, null);
  assert.equal(full.json.holds[0].state, "ACKED");
  assert.equal(full.json.anchors.length, 1);

  await new Promise((r) => setTimeout(r, 50));
  ctl.abort();
  await stream;
  for (const t of ["SignalShared", "SignalLookedUp", "CaseOpened", "EvidenceAnchored", "HoldRequested", "HoldAcked"]) {
    assert.ok(events.includes(t), `SSE missing ${t}: ${events}`);
  }
});

test("keeper with mock clock escalates a missed deadline", async () => {
  const opened = await call("POST", "/cases", "BankBMSP", { alert_ref_hash: H("1") });
  const caseId = opened.json.case.case_id;
  await call("POST", `/cases/${caseId}/evidence`, "BankBMSP", { merkle_root: H("2"), manifest_hash: H("3"), leaf_count: 2 });
  const t0 = new Date("2026-12-01T10:05:00Z");
  const hdr = { "X-Mock-Now": t0.toISOString() };
  const hold = await call("POST", "/holds", "BankBMSP", {
    case_id: caseId, holding_msp: "CoopBankMSP", account_fingerprint: H("4"), amount_paise: 1000,
    expiry_at: "2026-12-31T10:05:00Z", ack_deadline_at: "2026-12-01T10:35:00Z",
  }, hdr);
  assert.equal(hold.status, 200, JSON.stringify(hold.json));
  const early = await call("POST", `/holds/${hold.json.hold.hold_id}/flag-missed`, "BankBMSP", {},
    { "X-Mock-Now": "2026-12-01T10:20:00Z" });
  assert.equal(early.status, 409);
  const evs = await gw.runKeeper(new Date("2026-12-01T10:40:00Z"));
  assert.ok(evs.some((e) => e.type === "HoldDeadlineMissed" && e.hold_id === hold.json.hold.hold_id));
  assert.equal((await call("GET", `/cases/${caseId}`, null)).json.case.state, "ESCALATED");
});

test("unknown route and bad body", async () => {
  assert.equal((await call("GET", "/nope", null)).status, 404);
  const res = await fetch(gw.url + "/cases", { method: "POST", headers: { "X-Org-Msp": "BankBMSP", "X-Actor": "analyst:x" }, body: "[1,2" });
  assert.equal(res.status, 400);
});
