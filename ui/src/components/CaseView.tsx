import { useEffect, useState } from "react";

import { api, rupees, rupeesShort, TYPOLOGY_LABEL, type BankId, type Config, type Investigation } from "../api.ts";
import { analystFor, bankLabel } from "../banks.ts";
import GraphView from "./GraphView.tsx";
import Narrative from "./Narrative.tsx";

const STEPS = ["Planning read-only checks", "Tracing funds within this bank", "Scoring against playbooks and past cases",
               "Writing and verifying the narrative"];

export default function CaseView({ alertId, bank, config, onBack }: {
  alertId: string; bank: BankId; config: Config; onBack: () => void;
}) {
  const [inv, setInv] = useState<Investigation | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [fault, setFault] = useState(false);
  const [useModel, setUseModel] = useState(config.llm_providers.length > 0 || config.demo_mode === "replay");
  const [step, setStep] = useState(0);

  const load = (refresh = false) => {
    setInv(null);
    setErr(null);
    setStep(0);
    const t = setInterval(() => setStep((s) => Math.min(s + 1, STEPS.length - 1)), 1400);
    api.investigate(alertId, { fault_inject: fault, use_model: useModel, refresh })
      .then(setInv)
      .catch((e) => setErr(e.message))
      .finally(() => clearInterval(t));
  };

  useEffect(() => load(), [alertId, fault, useModel]); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <>
      <div className="case-head">
        <div>
          <button className="btn btn-sm" onClick={onBack}>← Alerts</button>
          <div className="eyebrow" style={{ marginTop: 16 }}>
            <span className="mono">{alertId}</span> · {bankLabel(bank)}
          </div>
          <h1 className="display">{inv ? (inv.result.tool_calls[0]?.data as { rule_name?: string } | undefined)?.rule_name ?? alertId : "Investigating…"}</h1>
          {inv && (
            <div className="case-meta">
              <span className={`pill pill-${inv.result.risk_level}`}>{inv.result.risk_level} risk · {inv.result.risk_score.toFixed(2)}</span>
              {inv.result.typologies.map((t) => <span key={t} className="pill pill-accent">{TYPOLOGY_LABEL[t] ?? t}</span>)}
              {inv.extras.signals_sent.filter((s) => s.signal_id).length > 0 && (
                <span className="pill pill-info">
                  Auto-signal sent to {[...new Set(inv.extras.signals_sent.map((s) => bankLabel(s.target_bank)))].join(", ")}
                </span>
              )}
              <span className="pill pill-low">narrative: {inv.extras.narrator_source}</span>
              <span className="pill pill-low">plan: {inv.extras.planner.used_default ? "default" : "model"}</span>
            </div>
          )}
        </div>
        <div style={{ display: "flex", gap: 16, alignItems: "center", flexWrap: "wrap" }}>
          <label className="toggle"><input type="checkbox" checked={useModel} onChange={(e) => setUseModel(e.target.checked)} />Model narrative</label>
          <label className="toggle"><input type="checkbox" checked={fault} onChange={(e) => setFault(e.target.checked)} />Inject a wrong number</label>
          <button className="btn btn-sm" onClick={() => load(true)}>Re-run</button>
        </div>
      </div>

      {err && <div className="error">{err}</div>}
      {!inv && !err && (
        <div className="card card-pad" aria-live="polite">
          <div className="loading-steps">
            {STEPS.map((s, i) => (
              <div key={s} style={{ display: "flex", gap: 10, alignItems: "center", color: i <= step ? "var(--text)" : "var(--text-faint)" }}>
                <span className={`pill ${i < step ? "pill-ok" : i === step ? "pill-accent" : "pill-low"}`}>{i < step ? "done" : i === step ? "running" : "queued"}</span>
                {s}
              </div>
            ))}
          </div>
        </div>
      )}
      {inv && (
        <div className="grid-case">
          <section className="card card-pad">
            <h2>Money trail</h2>
            <p className="muted" style={{ marginTop: -6 }}>
              What {bankLabel(bank)} can see. {inv.graph.exits.length > 0 && <>Beyond the dashed boundary the funds sit at {inv.graph.exits.map(bankLabel).join(", ")}.</>}
            </p>
            <GraphView graph={inv.graph} />
          </section>
          <Narrative inv={inv} />
          <div className="stack">
            <RiskCard inv={inv} />
            <ActionPanel inv={inv} bank={bank} ledger={config.ledger} />
            <EvidenceCard inv={inv} />
          </div>
        </div>
      )}
    </>
  );
}

function RiskCard({ inv }: { inv: Investigation }) {
  const r = inv.extras.risk;
  const bars: Array<[string, number]> = [["Playbook rules", r.rule_score * r.benign_discount], ["Similar past cases", r.case_score],
                                         ["Cross-bank signal", r.signal_bonus / 0.15]];
  return (
    <section className="card card-pad">
      <div className="eyebrow">Risk score (computed by code)</div>
      <div className="score"><span className="num">{r.score.toFixed(2)}</span><span className={`pill pill-${r.level}`}>{r.level}</span></div>
      <div className="bars">
        {bars.map(([label, v]) => (
          <div key={label} className="bar">
            <span>{label}</span>
            <div className="bar-track"><div className="bar-fill" style={{ width: `${Math.round(Math.min(1, v) * 100)}%` }} /></div>
            <span className="mono">{Math.round(Math.min(1, v) * 100)}%</span>
          </div>
        ))}
      </div>
      <div className="fired">
        {Object.entries(r.fired).map(([t, why]) => (
          <div key={t}><span>{TYPOLOGY_LABEL[t] ?? t}</span><span className="muted mono" style={{ fontSize: 11.5 }}>{why}</span></div>
        ))}
        {Object.keys(r.fired).length === 0 && <span className="muted">No playbook pattern met.</span>}
        {r.benign_discount < 1 && <span className="muted">Long-standing business account: rule score discounted.</span>}
      </div>
    </section>
  );
}

function ActionPanel({ inv, bank, ledger }: { inv: Investigation; bank: BankId; ledger: boolean }) {
  const a = inv.result.recommended_action;
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const own = a.holds.filter((h) => h.bank_id === bank);
  const other = a.holds.filter((h) => h.bank_id !== bank);
  const totalOther = other.reduce((s, h) => s + h.hold_amount_paise, 0);
  const holdCalc = inv.result.tool_calls.find((t) => t.tool === "hold_calculator")?.data as
    | { hold_amount_paise: number; innocent_balance_paise: number; balance_paise: number } | undefined;

  const run = async (fn: () => Promise<string>) => {
    setBusy(true);
    setMsg(null);
    try {
      setMsg({ ok: true, text: await fn() });
    } catch (e) {
      setMsg({ ok: false, text: (e as Error).message });
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="card card-pad">
      <div className="eyebrow">Recommended action</div>
      <h2 style={{ marginTop: 4 }}>{a.type === "request_partial_hold" ? "Partial hold on traced funds" : a.type === "escalate" ? "Escalate for review" : "Dismiss"}</h2>
      {a.type === "request_partial_hold" && (
        <>
          {other.length > 0 && (
            <>
              <div className="big-money">{rupeesShort(totalOther)}</div>
              <div className="muted">to request from {[...new Set(other.map((h) => bankLabel(h.bank_id)))].join(", ")} across {other.length} account{other.length > 1 ? "s" : ""}</div>
            </>
          )}
          {own.length > 0 && holdCalc && (
            <p className="note">
              Own account: hold {rupees(holdCalc.hold_amount_paise)} of {rupees(holdCalc.balance_paise)}.{" "}
              <span className="protected">{rupees(holdCalc.innocent_balance_paise)} stays usable</span>, not a full freeze.
            </p>
          )}
          <ul className="hold-list">
            {other.map((h) => (
              <li key={h.account}><span className="mono">{h.account}</span><span>{rupees(h.hold_amount_paise)}</span></li>
            ))}
          </ul>
        </>
      )}
      <div className="actions">
        <button className="btn btn-primary" disabled={busy || !ledger || a.type !== "request_partial_hold"}
                onClick={() => run(async () => {
                  const r = await api.hold(inv.result.alert_id, analystFor(bank));
                  return `Case ${r.case_id}: evidence anchored, ${r.requested.length} hold request(s) sent${r.internal.length ? ", own lien noted" : ""}.`;
                })}>
          Request partial holds
        </button>
        <div style={{ display: "flex", gap: 8 }}>
          <button className="btn" style={{ flex: 1 }} disabled={busy || !ledger}
                  onClick={() => run(async () => `Escalated: case ${(await api.escalate(inv.result.alert_id, analystFor(bank), "needs second review")).case_id}`)}>
            Escalate
          </button>
          <button className="btn" style={{ flex: 1 }} disabled={busy}
                  onClick={() => run(async () => (await api.dismiss(inv.result.alert_id, analystFor(bank)), "Dismissed and logged."))}>
            Dismiss
          </button>
        </div>
      </div>
      {!ledger && <p className="note">Start the ledger gateway to send hold requests: <span className="mono">cd ledger; npm run gateway</span></p>}
      {msg && <div className={msg.ok ? "success" : "error"} style={{ marginTop: 12 }}>{msg.text}</div>}
      <p className="note">The copilot never freezes anything. Holds need your decision and the holding bank's acknowledgement.</p>
    </section>
  );
}

function EvidenceCard({ inv }: { inv: Investigation }) {
  const [state, setState] = useState<string | null>(null);
  const m = inv.result.manifest as Record<string, string>;
  const verify = async () => {
    setState("checking…");
    try {
      const p = await api.proof(inv.result.alert_id, 1);
      setState(`Item 1 of ${p.leaf_count} proven against the root with ${p.proof.length} hashes.`);
    } catch (e) {
      setState((e as Error).message);
    }
  };
  return (
    <section className="card card-pad">
      <div className="eyebrow">Evidence fingerprint</div>
      <div className="mono" style={{ wordBreak: "break-all", marginTop: 6 }}>{m.evidence_merkle_root}</div>
      <p className="note">Merkle root over {inv.result.tool_calls.length} tool outputs and the narrative. Anchored on the shared ledger when you act; any single item can be disclosed with a proof.</p>
      <button className="btn btn-sm" onClick={verify}>Check a Merkle proof</button>
      {state && <p className="note">{state}</p>}
    </section>
  );
}
