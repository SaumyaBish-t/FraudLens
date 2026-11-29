import { useCallback, useEffect, useState } from "react";

import { api, rupees, timeUntil, type BankId, type Config, type IncomingHold, type LedgerEvent } from "../api.ts";
import { analystFor, bankLabel } from "../banks.ts";
import ActivityFeed from "./ActivityFeed.tsx";

const STATE_PILL: Record<string, string> = {
  REQUESTED: "pill-medium", ACKED: "pill-ok", REJECTED: "pill-low", DEADLINE_MISSED: "pill-high", RELEASED: "pill-low", EXPIRED: "pill-low",
};

export default function Inbox({ bank, config, events }: { bank: BankId; config: Config; events: LedgerEvent[] }) {
  const [rows, setRows] = useState<IncomingHold[] | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [rejecting, setRejecting] = useState<string | null>(null);
  const [reason, setReason] = useState("");

  const refresh = useCallback(() => {
    if (!config.ledger) return;
    api.incoming(bank).then(setRows).catch((e) => setErr(e.message));
  }, [bank, config.ledger]);

  useEffect(() => {
    setRows(null);
    refresh();
  }, [refresh]);

  const lastEvent = events[0]?.event_id;
  useEffect(() => refresh(), [lastEvent, refresh]);

  const act = async (action: "ack" | "reject" | "release", h: IncomingHold) => {
    setBusy(h.hold_id);
    setErr(null);
    try {
      await api.holdAction(action, h.hold_id, bank, analystFor(bank), action === "reject" ? reason : "");
      setRejecting(null);
      setReason("");
      refresh();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(null);
    }
  };

  const pending = rows?.filter((r) => r.state === "REQUESTED" || r.state === "DEADLINE_MISSED") ?? [];
  const totalHoldable = pending.reduce((s, r) => s + (r.holdable_paise ?? 0), 0);

  return (
    <>
      <div className="page-head">
        <div>
          <div className="eyebrow">{bankLabel(bank)} · counterparty view</div>
          <h1 className="display">Hold requests</h1>
          <p>Requests other banks sent for accounts you hold, matched by privacy-preserving fingerprint. Acknowledge to place a hold on the traced amount only.</p>
        </div>
        {pending.length > 0 && (
          <div className="card card-pad" style={{ minWidth: 240 }}>
            <div className="eyebrow">Can still be held now</div>
            <div className="big-money">{rupees(totalHoldable)}</div>
            <div className="muted">{pending.length} pending request{pending.length > 1 ? "s" : ""}</div>
          </div>
        )}
      </div>
      {!config.ledger && <div className="error">The ledger gateway is not running. Start it with <span className="mono">cd ledger; npm run gateway</span> and restart the API.</div>}
      {err && <div className="error" style={{ marginBottom: 12 }}>{err}</div>}
      <div className="grid-2">
        <div className="card">
          {config.ledger && !rows && <div className="card-pad loading-steps">{[0, 1, 2].map((i) => <div key={i} className="skeleton" />)}</div>}
          {rows && rows.length === 0 && <div className="empty">No hold requests for {bankLabel(bank)} yet.</div>}
          {rows && rows.length > 0 && (
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr><th>From</th><th>Account</th><th>Requested</th><th className="hide-sm">Balance now</th><th>State</th><th /></tr>
                </thead>
                <tbody>
                  {rows.map((h) => (
                    <tr key={h.hold_id} style={{ cursor: "default" }}>
                      <td>{bankLabel(h.requesting_msp)}<div className="mono faint" style={{ fontSize: 11 }}>{h.hold_id}</div></td>
                      <td className="mono">{h.account ?? "no match"}</td>
                      <td>
                        {h.held_amount_paise ? <>held {rupees(h.held_amount_paise)}<div className="faint" style={{ fontSize: 12 }}>of {rupees(h.amount_paise)} requested</div></> : rupees(h.amount_paise)}
                        {!h.held_amount_paise && h.holdable_paise !== null && h.holdable_paise < h.amount_paise && (
                          <div className="muted" style={{ fontSize: 12 }}>holdable {rupees(h.holdable_paise)}</div>
                        )}
                      </td>
                      <td className="hide-sm">{h.balance_paise !== null ? rupees(h.balance_paise) : "—"}</td>
                      <td>
                        <span className={`pill ${STATE_PILL[h.state] ?? "pill-low"}`}>{h.state.toLowerCase().replace("_", " ")}</span>
                        {h.state === "REQUESTED" && <div className="faint" style={{ fontSize: 11.5 }}>ack due {timeUntil(h.ack_deadline_at)}</div>}
                      </td>
                      <td style={{ whiteSpace: "nowrap" }}>
                        {(h.state === "REQUESTED" || h.state === "DEADLINE_MISSED") && rejecting !== h.hold_id && (
                          <>
                            <button className="btn btn-primary btn-sm" disabled={busy === h.hold_id} onClick={() => act("ack", h)}>Acknowledge</button>{" "}
                            <button className="btn btn-sm" disabled={busy === h.hold_id} onClick={() => setRejecting(h.hold_id)}>Reject</button>
                          </>
                        )}
                        {h.state === "ACKED" && !h.release_approvals.includes(`${bank}MSP` as never) && (
                          <button className="btn btn-sm" disabled={busy === h.hold_id} onClick={() => act("release", h)}
                                  title="Release needs both banks to approve">Approve release</button>
                        )}
                        {h.state === "ACKED" && h.release_approvals.includes(`${bank}MSP` as never) && (
                          <span className="faint" style={{ fontSize: 12 }}>release approved; waiting for {bankLabel(h.requesting_msp)}</span>
                        )}
                        {rejecting === h.hold_id && (
                          <span style={{ display: "inline-flex", gap: 6 }}>
                            <input aria-label="Reason" placeholder="Reason" value={reason} onChange={(e) => setReason(e.target.value)}
                                   style={{ border: "1px solid var(--border-strong)", borderRadius: 999, padding: "5px 10px", background: "var(--surface)", color: "var(--text)" }} />
                            <button className="btn btn-sm btn-danger" disabled={!reason || busy === h.hold_id} onClick={() => act("reject", h)}>Send</button>
                            <button className="btn btn-sm" onClick={() => setRejecting(null)}>Cancel</button>
                          </span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
        <ActivityFeed events={events} title="Shared ledger activity" />
      </div>
    </>
  );
}
