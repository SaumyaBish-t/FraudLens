import { useCallback, useEffect, useState } from "react";

import { api, EVENT_LABEL, rupees, timeUntil, type BankId, type HoldRequest, type LedgerEvent } from "../api.ts";
import { analystFor, bankLabel } from "../banks.ts";

const HOLD_PILL: Record<string, string> = {
  REQUESTED: "pill-medium", ACKED: "pill-ok", REJECTED: "pill-low", DEADLINE_MISSED: "pill-high", RELEASED: "pill-low", EXPIRED: "pill-low",
};
const CASE_PILL: Record<string, string> = {
  OPENED: "pill-low", EVIDENCE_ANCHORED: "pill-info", HOLDS_ACTIVE: "pill-accent", ESCALATED: "pill-high", CLOSED: "pill-low",
};

function eventLine(e: LedgerEvent, accounts: Record<string, string | null>): string {
  const p = e.payload as Record<string, unknown>;
  const acct = e.hold_id ? accounts[e.hold_id] : null;
  switch (e.type) {
    case "EvidenceAnchored": return `Merkle root ${String(p.merkle_root).slice(0, 10)}… over ${String(p.leaf_count)} items`;
    case "HoldRequested": return `${acct ?? "account"} at ${bankLabel(String(p.holding_msp))} · ${rupees(Number(p.amount_paise))}`;
    case "HoldAcked": return `${acct ?? "hold"} acknowledged by ${bankLabel(e.msp)}${p.late ? " (late)" : ""}` +
      (p.held_amount_paise !== undefined ? ` · held ${rupees(Number(p.held_amount_paise))} of ${rupees(Number(p.requested_paise))}` : "");
    case "HoldRejected": return `${acct ?? "hold"} rejected: ${String(p.reason)}`;
    case "HoldReleaseApproved": return `${bankLabel(e.msp)} approved release of ${acct ?? "hold"}`;
    case "HoldReleased": return `${acct ?? "hold"} released (both banks approved)`;
    case "HoldDeadlineMissed": return `${acct ?? "hold"}: acknowledgement deadline missed, case escalated`;
    case "CaseEscalated": return String(p.reason ?? "escalated");
    default: return bankLabel(e.msp);
  }
}

export default function CaseLedger({ caseId, bank, events, merkleRoot }: {
  caseId: string; bank: BankId; events: LedgerEvent[]; merkleRoot: string;
}) {
  const [data, setData] = useState<Awaited<ReturnType<typeof api.ledgerCase>> | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const refresh = useCallback(() => {
    api.ledgerCase(caseId).then(setData).catch((e) => setErr(e.message));
  }, [caseId]);

  useEffect(refresh, [refresh]);
  const relevant = events.find((e) => e.case_id === caseId)?.event_id;
  useEffect(() => {
    if (relevant) refresh();
  }, [relevant, refresh]);

  const release = async (h: HoldRequest) => {
    setBusy(h.hold_id);
    try {
      await api.holdAction("release", h.hold_id, bank, analystFor(bank));
      refresh();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(null);
    }
  };

  if (!data) return <section className="card card-pad"><h2>Shared ledger record</h2>{err ? <div className="error">{err}</div> : <div className="skeleton" />}</section>;

  const c = data.case.case;
  const holds = data.case.holds;
  const anchor = data.case.anchors[0];
  // released and expired holds were acknowledged first, so they still count here
  const acked = holds.filter((h) => h.state === "ACKED" || h.state === "RELEASED" || h.state === "EXPIRED").length;
  const held = holds.filter((h) => h.state === "ACKED").reduce((s, h) => s + (h.held_amount_paise ?? h.amount_paise), 0);
  const myMsp = `${bank}MSP`;

  return (
    <section className="card card-pad">
      <div className="section-head">
        <h2>Shared ledger record</h2>
        <span className={`pill ${CASE_PILL[c.state] ?? "pill-low"}`}>{c.state.toLowerCase().replace("_", " ")}</span>
      </div>
      <div className="muted mono" style={{ fontSize: 12 }}>{c.case_id}</div>
      {anchor && (
        <p className="note">
          Evidence anchored by {bankLabel(anchor.anchored_by)}:{" "}
          {anchor.merkle_root === merkleRoot
            ? <span className="protected">matches this investigation's Merkle root</span>
            : <span style={{ color: "var(--danger)", fontWeight: 600 }}>does not match this investigation</span>}
        </p>
      )}
      {holds.length > 0 && (
        <>
          <div className="ledger-stats">
            <div><div className="eyebrow">Acknowledged</div><div className="kpi-v">{acked}/{holds.length}</div></div>
            <div><div className="eyebrow">Held now</div><div className="kpi-v">{rupees(held).replace(/\.\d\d$/, "")}</div></div>
          </div>
          <ul className="hold-list">
            {holds.map((h) => {
              const mine = h.requesting_msp === myMsp || h.holding_msp === myMsp;
              const canRelease = mine && h.state === "ACKED" && !h.release_approvals.includes(myMsp as never);
              return (
                <li key={h.hold_id} style={{ alignItems: "center" }}>
                  <span>
                    <span className="mono">{data.accounts[h.hold_id] ?? h.hold_id}</span>
                    <span className="faint" style={{ fontSize: 12 }}> · {bankLabel(h.holding_msp)}</span>
                    {h.state === "REQUESTED" && <span className="faint" style={{ fontSize: 12 }}> · ack due {timeUntil(h.ack_deadline_at)}</span>}
                    {h.held_amount_paise !== null && h.held_amount_paise !== undefined && (
                      <span className="faint" style={{ fontSize: 12 }}> · held {rupees(h.held_amount_paise)}{h.held_amount_paise < h.amount_paise ? ` of ${rupees(h.amount_paise)}` : ""}</span>
                    )}
                    {h.release_approvals.length > 0 && h.state === "ACKED" && (
                      <span className="faint" style={{ fontSize: 12 }}> · release approved by {h.release_approvals.map(bankLabel).join(", ")}</span>
                    )}
                  </span>
                  <span style={{ display: "inline-flex", gap: 8, alignItems: "center" }}>
                    {canRelease && (
                      <button className="link-btn" style={{ padding: 0 }} disabled={busy === h.hold_id} onClick={() => release(h)}>
                        Approve release
                      </button>
                    )}
                    <span className={`pill ${HOLD_PILL[h.state] ?? "pill-low"}`}>{h.state.toLowerCase().replace("_", " ")}</span>
                  </span>
                </li>
              );
            })}
          </ul>
          <p className="note">Release needs both banks to approve. The keeper flags missed acknowledgement deadlines and escalates the case.</p>
        </>
      )}
      <h3 style={{ marginTop: 16 }}>Timeline</h3>
      <ol className="timeline">
        {data.history.map((e) => (
          <li key={e.event_id}>
            <div className="t">{EVENT_LABEL[e.type] ?? e.type}</div>
            <div className="muted" style={{ fontSize: 12.5 }}>{eventLine(e, data.accounts)}</div>
            <div className="mono faint" style={{ fontSize: 11 }}>{new Date(e.ts).toISOString().slice(11, 19)} UTC · {e.actor} · {e.tx_id.slice(0, 18)}</div>
          </li>
        ))}
      </ol>
      {err && <div className="error" style={{ marginTop: 10 }}>{err}</div>}
    </section>
  );
}
