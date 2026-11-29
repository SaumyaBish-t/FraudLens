// Integration test against the local Fabric network. Runs via `npm run test:fabric` (or FABRIC_IT=1); skipped otherwise:
//   node --experimental-strip-types network/fabric.ts up && ... deploy
//   npm run test:fabric
import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { join, resolve } from "node:path";

import { startGateway } from "../src/server.ts";
import { FabricLedger } from "../src/fabricLedger.ts";

const CFG = process.env.FABRIC_CFG_DIR ?? resolve(import.meta.dirname, "../../network/_cfg");
// npm sets npm_lifecycle_event for the script it runs, and node --test passes the env on to each test file
const asked = process.env.FABRIC_IT === "1" || process.env.npm_lifecycle_event === "test:fabric";
const enabled = asked && existsSync(join(CFG, "profile.json"));
const rnd = (n = 64) => [...Array(n)].map(() => "0123456789abcdef"[Math.floor(Math.random() * 16)]).join("");
const iso = (min: number) => new Date(Date.now() + min * 60_000).toISOString().replace(/\.\d{3}Z$/, "Z");

test("fabric: case -> evidence -> signal -> hold with key-level endorsement -> dual release", { skip: !enabled, timeout: 240_000 }, async () => {
  const ledger = new FabricLedger(CFG);
  const gw = await startGateway({ port: 0, ledger, keeperIntervalMs: 0, allowMockClock: false });
  const call = async (method: string, path: string, msp: string, actor: string, body?: object) => {
    const r = await fetch(gw.url + path, {
      method,
      headers: { "Content-Type": "application/json", "X-Org-Msp": msp, "X-Actor": actor },
      body: body ? JSON.stringify(body) : undefined,
    });
    return { status: r.status, body: (await r.json()) as any };
  };
  try {
    assert.equal((await (await fetch(gw.url + "/health")).json() as any).impl, "fabric");

    // wait for the chaincode container to accept connections (cold start reads node_modules over a bind mount)
    for (let i = 0; ; i++) {
      const r = await call("GET", "/cases/C-000000", "BankBMSP", "analyst:it");
      if (r.status === 404) break;
      if (i > 30) assert.fail(`chaincode not reachable: ${JSON.stringify(r.body)}`);
      await new Promise((res) => setTimeout(res, 3000));
    }

    const opened = await call("POST", "/cases", "BankBMSP", "analyst:it-b", { alert_ref_hash: rnd() });
    assert.equal(opened.status, 200, JSON.stringify(opened.body));
    const caseId = opened.body.case.case_id as string;
    assert.equal(opened.body.event.type, "CaseOpened");

    const ev = await call("POST", `/cases/${caseId}/evidence`, "BankBMSP", "analyst:it-b",
      { merkle_root: rnd(), manifest_hash: rnd(), leaf_count: 7 });
    assert.equal(ev.status, 200, JSON.stringify(ev.body));

    // private signal: BankB -> CoopBank's implicit collection; only CoopBank can see it
    const fp = rnd();
    const shared = await call("POST", "/signals", "BankBMSP", "system:BankBMSP",
      { target_msp: "CoopBankMSP", fingerprint: fp, epoch: "2026-11", typology: "FANOUT", score_band: "high" });
    assert.equal(shared.status, 200, JSON.stringify(shared.body));
    assert.ok(!JSON.stringify(shared.body.event).includes(fp), "fingerprint must not appear in the public event");
    const seen = await call("GET", `/signals/${fp}`, "CoopBankMSP", "analyst:it-coop");
    assert.equal(seen.status, 200, JSON.stringify(seen.body));
    assert.equal(seen.body.signals.length, 1);
    const notSeen = await call("GET", `/signals/${fp}`, "BankAMSP", "analyst:it-a");
    assert.equal(notSeen.body.signals.length, 0);

    const held = await call("POST", "/holds", "BankBMSP", "analyst:it-b", {
      case_id: caseId, holding_msp: "CoopBankMSP", account_fingerprint: fp, amount_paise: 527159115,
      expiry_at: iso(24 * 60), ack_deadline_at: iso(30),
    });
    assert.equal(held.status, 200, JSON.stringify(held.body));
    const holdId = held.body.hold.hold_id as string;

    // key-level policy: an ack endorsed by CoopBank alone is rejected at validation, even though the
    // chaincode-level policy (any one org) would accept it
    await assert.rejects(
      (ledger as any).submit("CoopBankMSP", "AckHold", { args: { hold_id: holdId, actor: "analyst:it-coop" }, endorsers: ["CoopBankMSP"] }),
      /ENDORSEMENT_POLICY_FAILURE|not committed/,
    );
    assert.equal((await call("GET", `/holds/${holdId}`, "CoopBankMSP", "analyst:it-coop")).body.state, "REQUESTED");

    assert.equal((await call("POST", `/holds/${holdId}/ack`, "BankBMSP", "analyst:it-b", {})).status, 403, "requester cannot ack");
    const acked = await call("POST", `/holds/${holdId}/ack`, "CoopBankMSP", "analyst:it-coop", { held_amount_paise: 184684454 });
    assert.equal(acked.status, 200, JSON.stringify(acked.body));
    assert.equal(acked.body.hold.state, "ACKED");
    assert.equal(acked.body.hold.held_amount_paise, 184684454);

    const listed = await call("GET", `/holds?msp=CoopBankMSP`, "CoopBankMSP", "analyst:it-coop");
    assert.ok(listed.body.some((h: any) => h.hold_id === holdId));

    await call("POST", `/holds/${holdId}/release`, "BankBMSP", "analyst:it-b");
    const rel = await call("POST", `/holds/${holdId}/release`, "CoopBankMSP", "analyst:it-coop");
    assert.equal(rel.status, 200, JSON.stringify(rel.body));
    assert.equal(rel.body.hold.state, "RELEASED");

    const hist = await call("GET", `/cases/${caseId}/history`, "RegulatorMSP", "analyst:it-reg");
    const types = hist.body.map((e: any) => e.type);
    for (const t of ["CaseOpened", "EvidenceAnchored", "HoldRequested", "HoldAcked"]) assert.ok(types.includes(t), `${t} in ${types}`);
  } finally {
    await gw.close();
  }
});
