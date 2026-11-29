import { useState } from "react";

import type { Investigation } from "../api.ts";

function trim(v: unknown, depth = 0): unknown {
  if (Array.isArray(v)) return v.length > 4 ? [...v.slice(0, 4).map((x) => trim(x, depth + 1)), `… ${v.length - 4} more`] : v.map((x) => trim(x, depth + 1));
  if (v && typeof v === "object") return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, trim(x, depth + 1)]));
  return v;
}

export default function Narrative({ inv }: { inv: Investigation }) {
  const [open, setOpen] = useState<string | null>(null);
  const r = inv.result;
  const calls = Object.fromEntries(r.tool_calls.map((t) => [t.call_id, t]));
  const fault = inv.extras.fault_claim_id ? inv.extras.first_attempt.find((c) => c.claim_id === inv.extras.fault_claim_id) : null;

  const preview = (ref: string) => {
    if (ref.startsWith("t") && calls[ref]) {
      const t = calls[ref];
      return `${t.call_id} · ${t.tool} · ${t.bank_scope}\n` + JSON.stringify(trim(t.data), null, 1);
    }
    if (ref.startsWith("case:")) return `Past case ${ref.slice(5)} (retrieval corpus)`;
    if (ref.startsWith("pb:")) return `Playbook rule ${ref.slice(3)}`;
    return ref;
  };

  return (
    <section className="card card-pad">
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", gap: 8, flexWrap: "wrap" }}>
        <h2>Verified narrative</h2>
        <span className="muted" style={{ fontSize: 12.5 }}>
          {Math.round(r.verifier.final_pass_rate * 100)}% of claims verified
          {r.verifier.attempts > 1 ? ` · first pass ${Math.round(r.verifier.first_pass_rate * 100)}%` : ""}
        </span>
      </div>
      {fault && (
        <div className="caught">
          <b>Verifier caught a wrong number.</b> First draft said: <em>“{fault.rendered}”</em>
          <div className="muted" style={{ marginTop: 4 }}>{fault.messages.join("; ")}. The claim was regenerated from tool output.</div>
        </div>
      )}
      <ul className="claims">
        {r.claims.map((c) => (
          <li key={c.claim.id} className={`claim ${c.verified ? "ok" : "bad"}`} onMouseLeave={() => setOpen(null)}>
            <span className="mark" aria-label={c.verified ? "verified" : "unverified"}>{c.verified ? "✓" : "?"}</span>
            <div>
              <div className="text">{c.rendered_text}</div>
              <div className="refs">
                {c.claim.refs.map((ref) => (
                  <span key={ref} className="chip" tabIndex={0} onMouseEnter={() => setOpen(`${c.claim.id}:${ref}`)}
                        onFocus={() => setOpen(`${c.claim.id}:${ref}`)} onBlur={() => setOpen(null)}>
                    {ref}
                  </span>
                ))}
                <span className="faint" style={{ fontSize: 11.5, marginLeft: 6 }}>{c.claim.kind}</span>
              </div>
            </div>
            {open?.startsWith(`${c.claim.id}:`) && <div className="pop">{preview(open.slice(c.claim.id.length + 1))}</div>}
          </li>
        ))}
      </ul>
      {r.open_questions.length > 0 && (
        <>
          <h3 style={{ marginTop: 16 }}>Open questions</h3>
          <ul style={{ margin: 0, paddingLeft: 18, color: "var(--text-muted)" }}>
            {r.open_questions.map((q) => <li key={q}>{q}</li>)}
          </ul>
        </>
      )}
      {r.disagreement && <p className="note">Model note: {r.disagreement}</p>}
    </section>
  );
}
