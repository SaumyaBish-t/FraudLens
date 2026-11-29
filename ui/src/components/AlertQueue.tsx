import { useEffect, useState } from "react";

import { api, timeAgo, type AlertRow, type BankId, type Config, type LedgerEvent } from "../api.ts";
import { bankLabel } from "../banks.ts";
import ActivityFeed from "./ActivityFeed.tsx";

export default function AlertQueue({ bank, config, events, onOpen }: {
  bank: BankId; config: Config; events: LedgerEvent[]; onOpen: (alertId: string) => void;
}) {
  const [rows, setRows] = useState<AlertRow[] | null>(null);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    setRows(null);
    api.alerts(bank).then(setRows).catch((e) => setErr(e.message));
  }, [bank]);

  const signalled = new Set(
    events.filter((e) => e.type === "SignalShared" && e.payload.target_msp === `${bank}MSP`).map((e) => e.payload.signal_id),
  );

  return (
    <>
      <div className="page-head">
        <div>
          <div className="eyebrow">{bankLabel(bank)} · fraud operations</div>
          <h1 className="display">Alert queue</h1>
          <p>Open an alert to let the copilot run read-only checks, score the risk and write a cited, machine-verified narrative. You decide every action.</p>
        </div>
        {signalled.size > 0 && <span className="pill pill-info">{signalled.size} cross-bank signal{signalled.size > 1 ? "s" : ""} received</span>}
      </div>
      <div className="grid-2">
        <div className="card">
          {err && <div className="error" style={{ margin: 16 }}>{err}</div>}
          {!rows && !err && (
            <div className="card-pad loading-steps">
              {[0, 1, 2, 3].map((i) => <div key={i} className="skeleton" style={{ width: `${90 - i * 12}%` }} />)}
            </div>
          )}
          {rows && rows.length === 0 && <div className="empty">No alerts for {bankLabel(bank)}.</div>}
          {rows && rows.length > 0 && (
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th>Alert</th>
                    <th>Rule</th>
                    <th className="hide-sm">Account</th>
                    <th>Risk</th>
                    <th className="hide-sm">Raised</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.slice(0, 60).map((r) => (
                    <tr key={r.alert_id} onClick={() => onOpen(r.alert_id)} tabIndex={0}
                        onKeyDown={(e) => e.key === "Enter" && onOpen(r.alert_id)}>
                      <td className="mono">
                        {r.alert_id}
                        {r.demo && <span className="pill pill-accent demo-tag">demo</span>}
                      </td>
                      <td className="rule">{r.rule_name}</td>
                      <td className="mono hide-sm">{r.account}</td>
                      <td>
                        {r.risk_level ? (
                          <span className={`pill pill-${r.risk_level}`}>{r.risk_level} · {r.risk_score?.toFixed(2)}</span>
                        ) : (
                          <span className="faint">not run</span>
                        )}
                      </td>
                      <td className="muted hide-sm">{timeAgo(r.triggered_at, config.scenario_now)}</td>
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
