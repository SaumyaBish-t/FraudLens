// FabricLedger: the LedgerEngine method surface, backed by the FraudLens chaincode on a Fabric 2.5
// channel through the Fabric Gateway client. The REST gateway picks it with LEDGER_IMPL=fabric.
//
// Differences from the in-process engine:
//   - the org identity is the org admin certificate from network/_cfg (Microfab); `ctx.msp` picks it
//   - `ctx.now` / `ctx.txId` are ignored: Fabric supplies the tx timestamp and id
//   - signal fields travel in the transient map; ShareSignal is endorsed by sender AND target peer so
//     the target's private data is in its transient store at commit (no reliance on gossip pull)
//   - hold updates are endorsed by both banks' peers, matching the key-level (SBE) policy
//   - submits are serialised: the demo has one gateway and MVCC conflicts are not worth retrying
import { createPrivateKey } from "node:crypto";
import { readFileSync } from "node:fs";
import { join } from "node:path";

import * as grpc from "@grpc/grpc-js";
import { connect, hash, signers, type Contract, type Gateway as FabricGateway } from "@hyperledger/fabric-gateway";

import type { HoldRequest, LedgerEvent, MspId } from "../../shared/src/contracts.ts";
import { LedgerError, type TxCtx } from "../../shared/src/engine.ts";

const CODES = ["BAD_REQUEST", "FORBIDDEN", "NOT_FOUND", "BAD_STATE"] as const;
const utf8 = new TextDecoder();

interface Profile {
  channel: string;
  chaincode: string;
  port: number;
  orgs: Record<string, { org: string; peer: string; cert: string; key: string }>;
}

interface OrgConn {
  grpc: grpc.Client;
  gateway: FabricGateway;
  contract: Contract;
}

/** Turn a Fabric error ("... chaincode response 500, NOT_FOUND: case C-1 not found") into a LedgerError. */
export function toLedgerError(e: unknown): Error {
  const err = e as { message?: string; details?: Array<{ message?: string }>; code?: number };
  const texts = [...(err.details ?? []).map((d) => d.message ?? ""), err.message ?? ""];
  for (const t of texts) {
    const m = new RegExp(`(${CODES.join("|")}): ([^\\n]*)`).exec(t);
    if (m) return new LedgerError(m[1] as (typeof CODES)[number], m[2]!.trim());
  }
  if ((err as { transactionId?: string }).transactionId && /commit|status/i.test(err.message ?? "")) {
    return new LedgerError("BAD_STATE", `transaction not committed: ${err.message}`);
  }
  return e instanceof Error ? e : new Error(String(e));
}

export class FabricLedger {
  readonly impl = "fabric";
  private conns = new Map<string, OrgConn>();
  private queue: Promise<unknown> = Promise.resolve();
  private profile: Profile;

  constructor(cfgDir: string, endpoint = "127.0.0.1") {
    this.profile = JSON.parse(readFileSync(join(cfgDir, "profile.json"), "utf8")) as Profile;
    for (const [msp, o] of Object.entries(this.profile.orgs)) {
      // Microfab routes by authority on one port, so dial loopback and name the peer in :authority.
      const client = new grpc.Client(`${endpoint}:${this.profile.port}`, grpc.credentials.createInsecure(), {
        "grpc.default_authority": `${o.peer}:${this.profile.port}`,
      });
      const gateway = connect({
        client,
        identity: { mspId: msp, credentials: readFileSync(join(cfgDir, o.cert)) },
        signer: signers.newPrivateKeySigner(createPrivateKey(readFileSync(join(cfgDir, o.key)))),
        hash: hash.sha256,
        evaluateOptions: () => ({ deadline: Date.now() + 10_000 }),
        endorseOptions: () => ({ deadline: Date.now() + 30_000 }),
        submitOptions: () => ({ deadline: Date.now() + 10_000 }),
        commitStatusOptions: () => ({ deadline: Date.now() + 60_000 }),
      });
      this.conns.set(msp, { grpc: client, gateway, contract: gateway.getNetwork(this.profile.channel).getContract(this.profile.chaincode) });
    }
  }

  private conn(msp: string): OrgConn {
    const c = this.conns.get(msp);
    if (!c) throw new LedgerError("FORBIDDEN", `no Fabric identity for ${msp}`);
    return c;
  }

  private async evaluate<T>(name: string, args: string[], msp = "RegulatorMSP"): Promise<T> {
    try {
      return JSON.parse(utf8.decode(await this.conn(msp).contract.evaluate(name, { arguments: args }))) as T;
    } catch (e) {
      throw toLedgerError(e);
    }
  }

  private submit<T extends { event: LedgerEvent }>(msp: string, name: string,
    opts: { args?: unknown; transient?: Record<string, unknown>; endorsers?: string[] }): Promise<T> {
    const run = async () => {
      try {
        const out = await this.conn(msp).contract.submit(name, {
          arguments: opts.args === undefined ? [] : [JSON.stringify(opts.args)],
          transientData: opts.transient
            ? Object.fromEntries(Object.entries(opts.transient).map(([k, v]) => [k, Buffer.from(JSON.stringify(v))]))
            : undefined,
          endorsingOrganizations: opts.endorsers ? [...new Set(opts.endorsers)] : undefined,
        });
        return JSON.parse(utf8.decode(out)) as T;
      } catch (e) {
        throw toLedgerError(e);
      }
    };
    const p = this.queue.then(run, run);
    this.queue = p.catch(() => undefined);
    return p;
  }

  /** Both banks on the hold must endorse any change to it (key-level policy set at RequestHold). */
  private async holdTx<T extends { event: LedgerEvent }>(ctx: TxCtx, name: string, req: Record<string, unknown>): Promise<T> {
    const hold = await this.getHold(String(req.hold_id));
    return this.submit<T>(ctx.msp, name, { args: { ...req, actor: ctx.actor }, endorsers: [hold.requesting_msp, hold.holding_msp] });
  }

  // ------------------------------------------------------------- transactions (LedgerEngine surface)
  openCase(ctx: TxCtx, req: object) {
    return this.submit<any>(ctx.msp, "OpenCase", { args: { ...req, actor: ctx.actor } });
  }
  anchorEvidence(ctx: TxCtx, req: object) {
    return this.submit<any>(ctx.msp, "AnchorEvidence", { args: { ...req, actor: ctx.actor } });
  }
  escalateCase(ctx: TxCtx, req: object) {
    return this.submit<any>(ctx.msp, "EscalateCase", { args: { ...req, actor: ctx.actor } });
  }
  closeCase(ctx: TxCtx, req: object) {
    return this.submit<any>(ctx.msp, "CloseCase", { args: { ...req, actor: ctx.actor } });
  }
  shareSignal(ctx: TxCtx, req: { target_msp: MspId } & Record<string, unknown>) {
    return this.submit<any>(ctx.msp, "ShareSignal", {
      transient: { signal: { ...req, actor: ctx.actor } },
      endorsers: [ctx.msp, req.target_msp],
    });
  }
  lookupSignal(ctx: TxCtx, req: { fingerprint: string }) {
    // only the caller's own peer holds its implicit collection
    return this.submit<any>(ctx.msp, "LookupSignal", { transient: { query: { ...req, actor: ctx.actor } }, endorsers: [ctx.msp] });
  }
  requestHold(ctx: TxCtx, req: object) {
    return this.submit<any>(ctx.msp, "RequestHold", { args: { ...req, actor: ctx.actor } });
  }
  ackHold(ctx: TxCtx, req: { hold_id: string } & Record<string, unknown>) {
    return this.holdTx<any>(ctx, "AckHold", req);
  }
  rejectHold(ctx: TxCtx, req: { hold_id: string } & Record<string, unknown>) {
    return this.holdTx<any>(ctx, "RejectHold", req);
  }
  approveRelease(ctx: TxCtx, req: { hold_id: string }) {
    return this.holdTx<any>(ctx, "ReleaseHold", req);
  }
  expireHold(ctx: TxCtx, req: { hold_id: string }) {
    return this.holdTx<any>(ctx, "ExpireHold", req);
  }
  flagMissedDeadline(ctx: TxCtx, req: { hold_id: string }) {
    return this.holdTx<any>(ctx, "FlagMissedDeadline", req);
  }

  // ------------------------------------------------------------- queries
  getCase(caseId: string) {
    return this.evaluate<any>("GetCase", [caseId]);
  }
  getHold(holdId: string) {
    return this.evaluate<HoldRequest>("GetHold", [holdId]);
  }
  history(caseId: string) {
    return this.evaluate<LedgerEvent[]>("GetCaseHistory", [caseId]);
  }
  listHolds(msp: string) {
    return this.evaluate<HoldRequest[]>("ListHolds", [msp]);
  }
  dueTimers(now: Date) {
    return this.evaluate<Array<{ hold_id: string; action: "flagMissedDeadline" | "expireHold" }>>("DueTimers", [now.toISOString()]);
  }

  close() {
    for (const c of this.conns.values()) {
      c.gateway.close();
      c.grpc.close();
    }
  }
}
