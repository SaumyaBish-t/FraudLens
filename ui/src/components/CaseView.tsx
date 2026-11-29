import { useEffect, useState } from "react";

import { api, rupees, rupeesShort, TYPOLOGY_LABEL, type BankId, type Config, type Investigation, type LedgerEvent } from "../api.ts";
import { analystFor, bankLabel } from "../banks.ts";
import CaseLedger from "./CaseLedger.tsx";
import GraphView from "./GraphView.tsx";
import Narrative from "./Narrative.tsx";

function phase(s: number, model: boolean): string {
  if (s < 3) return "Planning read-only checks";
  if (s < 7) return "Running bank-scoped tools and tracing funds";
  return model ? "Writing and verifying the narrative (model calls can take up to a minute)" : "Scoring and verifying";
}

type Tool = Investigation["result"]["tool_calls"][number];
const dataOf = <T,>(t: Tool | undefined) => t?.data as T | undefined;

function Headline({ inv }: { inv: Investigation }) {
  const r = inv.result;
  const acct = (r.tool_calls[0]?.data as { account: string }).account;
  const traces = r.tool_calls.filter((t) => t.tool === "trace_funds" && (t.data as { root_account: string }).root_account === acct);
  const trace = dataOf<{ root_tainted_paise: number; total_traced_paise: number; root_ts: string;
                         paths: Array<{ hops: Array<{ ts: string; from_account: string }>; exits_to_bank: string | null; terminal_account: string }> }>(
    traces.sort((a, b) => (b.data as { root_tainted_paise: number }).root_tainted_paise - (a.data as { root_tainted_paise: number }).root_tainted_paise)[0]);
  const hold = dataOf<{ hold_amount_paise: number; innocent_balance_paise: number }>(r.tool_calls.find((t) => t.tool === "hold_calculator"));
  const firstHops = trace?.paths.map((p) => p.hops[0]).filter((h) => h && h.from_account === acct) ?? [];
  const lastOut = firstHops.length ? Math.max(...firstHops.map((h) => new Date(h!.ts).getTime())) : null;
  const minutes = trace && lastOut ? Math.max(1, Math.round((lastOut - new Date(trace.root_ts).getTime()) / 60000)) : null;
  const reached = new Set(trace?.paths.map((p) => p.terminal_account) ?? []).size;
  const cards = [
    { k: "Received", v: trace ? rupeesShort(trace.root_tainted_paise) : "—", s: "largest recent inflow" },
    { k: "Moved on", v: trace ? rupeesShort(trace.total_traced_paise) : "—", s: minutes ? `within ${minutes} min` : "nothing moved yet" },
    { k: "Accounts reached", v: String(reached || 0), s: inv.graph.exits.length ? `at ${inv.graph.exits.map(bankLabel).join(", ")}` : "inside this bank" },
    { k: "Holdable here", v: hold ? rupeesShort(hold.hold_amount_paise) : "—", s: hold ? `${rupees(hold.innocent_balance_paise)} stays usable` : "no traced balance" },
  ];
  return (
    <div className="kpis">
      {cards.map((c) => (
        <div key={c.k} className="kpi">
          <div className="eyebrow">{c.k}</div>
          <div className="kpi-v">{c.v}</div>
          <div className="muted kpi-s">{c.s}</div>
        </div>
      ))}
    </div>
  );
}

export default function CaseView({ alertId, bank, config, events, onBack }: {
  alertId: string; bank: BankId; config: Config; events: LedgerEvent[]; onBack: () => void;
}) {
  const [caseId, setCaseId] = useState<string | null>(null);
  const [inv, setInv] = useState<Investigation | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [fault, setFault] = useState(false);
  const [useModel, setUseModel] = useState(config.llm_providers.length > 0 || config.demo_mode === "replay");
  const [elapsed, setElapsed] = useState(0);
  const [took, setTook] = useState<number | null>(null);

  const load = (refresh = false) => {
    setInv(null);
    setErr(null);
    setElapsed(0);
    const t0 = Date.now();
    const t = setInterval(() => setElapsed(Math.round((Date.now() - t0) / 1000)), 500);
    api.investigate(alertId, { fault_inject: fault, use_model: useModel, refresh })
      .then((x) => {
        setInv(x);
        if (x.ledger_case_id) setCaseId(x.ledger_case_id);
        setTook((Date.now() - t0) / 1000);
      })
      .catch((e) => setErr(e.message))
      .finally(() => clearInterval(t));
  };

  useEffect(() => load(), [alertId, fault, useModel]); // eslint-disable-line react-hooks/exhaustive-deps

  const r = inv?.result;
  const signalled = inv ? [...new Set(inv.extras.signals_sent.filter((s) => s.signal_id).map((s) => bankLabel(s.target_bank)))] : [];
  const title = r ? (r.tool_calls[0]?.data as { rule_name?: string } | undefined)?.rule_name ?? alertId : "Investigating…";

  return (
    <>
      <div className="case-head">
        <div style={{ minWidth: 0 }}>
          <button className="btn btn-sm" onClick={onBack}>← Alerts</button>
          <div className="eyebrow" style={{ marginTop: 16 }}>
            <span className="mono">{alertId}</span> · {bankLabel(bank)}
            {r && <> · <span className="mono">{(r.tool_calls[0]?.data as { account: string }).account}</span></>}
          </div>
          <h1 className="display">{title}</h1>
          {r && inv && (
            <div className="case-meta">
              <span className={`pill pill-${r.risk_level}`}>{r.risk_level} risk · {r.risk_score.toFixed(2)}</span>
              {r.typologies.map((t) => <span key={t} className="pill pill-accent">{TYPOLOGY_LABEL[t] ?? t}</span>)}
              {signalled.length > 0 && <span className="pill pill-info">Early warning sent to {signalled.join(", ")}</span>}
            </div>
          )}
        </div>
        <div className="case-controls">
          <label className="toggle"><input type="checkbox" checked={useModel} onChange={(e) => setUseModel(e.target.checked)} />Model narrative</label>
          <label className="toggle"><input type="checkbox" checked={fault} onChange={(e) => setFault(e.target.checked)} />Inject a wrong number</label>
          <button className="btn btn-sm" onClick={() => load(true)} disabled={!inv && !err}>Re-run</button>
        </div>
      </div>

      {err && <div className="error">{err}</div>}
      {!inv && !err && (
        <div className="card card-pad loading" aria-live="polite">
          <div className="spinner" aria-hidden />
          <div>
            <div style={{ fontWeight: 600 }}>{phase(elapsed, useModel)}</div>
            <div className="muted mono" style={{ fontSize: 12 }}>{elapsed}s elapsed</div>
          </div>
        </div>
      )}
      {inv && r && (
        <>
          <Headline inv={inv} />
          <section className="card card-pad" style={{ marginBottom: 16 }}>
            <div className="section-head">
              <h2>Money trail</h2>
              <span className="muted" style={{ fontSize: 12.5 }}>What {bankLabel(bank)} can see from its own records</span>
            </div>
            <GraphView graph={inv.graph} />
          </section>
          <div className="grid-case">
            <Narrative inv={inv} />
            <div className="stack">
              <ActionPanel inv={inv} bank={bank} ledger={config.ledger} decidedCase={caseId} onCase={setCaseId} />
              {caseId && <CaseLedger caseId={caseId} bank={bank} events={events} merkleRoot={String(r.manifest.evidence_merkle_root)} />}
              <RiskCard inv={inv} />
              <EvidenceCard inv={inv} />
            </div>
          </div>
          <p className="run-info">
            Plan: {inv.extras.planner.used_default ? "default (model unavailable)" : "model"} · Narrative: {inv.extras.narrator_source}
            {inv.extras.narrator_source === "template" && useModel ? " (model output unusable, fell back)" : ""} · {r.tool_calls.length} tool calls
            · {Math.round(r.verifier.final_pass_rate * 100)}% verified{took !== null ? ` · ${took.toFixed(1)}s` : ""}
          </p>
        </>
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

function ActionPanel({ inv, bank, ledger, decidedCase, onCase }: {
  inv: Investigation; bank: BankId; ledger: boolean; decidedCase: string | null; onCase: (caseId: string) => void;
}) {
  const a = inv.result.recommended_action;
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [showAll, setShowAll] = useState(false);
  const [decided, setDecided] = useState<"hold" | "escalate" | "dismiss" | null>(decidedCase ? "hold" : null);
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
          {other.length > 0 && (
            <>
              <ul className="hold-list">
                {(showAll ? other : other.slice(0, 4)).map((h) => (
                  <li key={h.account}><span className="mono">{h.account}</span><span>{rupees(h.hold_amount_paise)}</span></li>
                ))}
              </ul>
              {other.length > 4 && (
                <button className="link-btn" onClick={() => setShowAll((v) => !v)}>
                  {showAll ? "Show fewer" : `Show all ${other.length} accounts`}
                </button>
              )}
            </>
          )}
        </>
      )}
      <div className="actions">
        <button className="btn btn-primary" disabled={busy || !ledger || a.type !== "request_partial_hold" || decided !== null}
                onClick={() => run(async () => {
                  const r = await api.hold(inv.result.alert_id, analystFor(bank));
                  setDecided("hold");
                  onCase(r.case_id);
                  return `Case ${r.case_id}: evidence anchored, ${r.requested.length} hold request(s) sent${r.internal.length ? ", own lien noted" : ""}. Waiting for acknowledgement.`;
                })}>
          {decided === "hold" ? "Hold requests sent" : "Request partial holds"}
        </button>
        <div style={{ display: "flex", gap: 8 }}>
          <button className="btn" style={{ flex: 1 }} disabled={busy || !ledger || decided !== null}
                  onClick={() => run(async () => {
                    const r = await api.escalate(inv.result.alert_id, analystFor(bank), "needs second review");
                    setDecided("escalate");
                    onCase(r.case_id);
                    return `Escalated: case ${r.case_id}`;
                  })}>
            Escalate
          </button>
          <button className="btn" style={{ flex: 1 }} disabled={busy || decided !== null}
                  onClick={() => run(async () => {
                    await api.dismiss(inv.result.alert_id, analystFor(bank));
                    setDecided("dismiss");
                    return "Dismissed and logged.";
                  })}>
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
