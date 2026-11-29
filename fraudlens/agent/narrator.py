"""Narrative step: tool outputs + code findings -> AgentOutput (claims with placeholders).

``narrate_llm`` asks the model; ``narrate_template`` builds the same structure deterministically
(offline fallback and the rules-only baseline). ``inject_fault`` breaks one claim on purpose for
the demo ("the verifier catches a wrong number").
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from fraudlens.agent.jsonio import extract_json
from fraudlens.agent.llm_port import LLM, LLMError, Message
from fraudlens.contracts.claims import ActionType, AgentOutput, Claim, ClaimKind, HoldLine, ProposedAction
from fraudlens.contracts.common import Typology
from fraudlens.contracts.crypto import sha256_hex
from fraudlens.contracts.tools import ToolName, ToolResult, TruncatedReason
from fraudlens.retrieval import playbooks
from fraudlens.scoring.risk import RiskBreakdown

SYSTEM_PROMPT = (Path(__file__).parent / "prompts" / "narrator_system.md").read_text(encoding="utf-8")
PROMPT_HASH = sha256_hex(SYSTEM_PROMPT.encode("utf-8"))
MAX_LIST = 12


@dataclass
class Findings:
    alert_account: str
    results: list[ToolResult]
    risk: RiskBreakdown
    action: ActionType
    holds: list[HoldLine] = field(default_factory=list)

    def first(self, tool: ToolName, account: str | None = None) -> ToolResult | None:
        if tool is ToolName.TRACE_FUNDS:
            ts = [r for r in self.results if r.tool is tool and (account is None or r.data.root_account == account)]
            return max(ts, key=lambda r: (r.data.root_tainted_paise, -int(r.call_id[1:]))) if ts else None
        for r in self.results:
            if r.tool is tool and (account is None or getattr(r.data, "account", getattr(r.data, "root_account", None)) == account):
                return r
        return None


# ---------------------------------------------------------------- prompt


def _compact(r: ToolResult) -> dict:
    d = r.data.model_dump(mode="json")
    if r.tool is ToolName.FANOUT_CHECK:
        d["transfers"] = [{k: t[k] for k in ("txn_id", "to_account", "to_bank_id", "amount_paise", "remark")}
                          for t in d["transfers"][:MAX_LIST]]
    if r.tool is ToolName.TRACE_FUNDS:
        d["paths"] = [{"hops": [{k: h[k] for k in ("to_account", "to_bank_id", "tainted_amount_paise", "share")}
                                for h in p["hops"]],
                       "terminal_account": p["terminal_account"], "exits_to_bank": p["exits_to_bank"],
                       "truncated_reason": p["truncated_reason"]} for p in d["paths"][:MAX_LIST]]
    if r.tool is ToolName.PLAYBOOK:
        d["rules"] = [{"playbook_id": x["playbook_id"], "title": x["title"]} for x in d["rules"]]
    if r.tool is ToolName.SIGNAL_LOOKUP:
        # drop per-run values (ids, timestamps, fingerprint) so a recorded demo replays from the cache
        # de-duplicated too: re-running an investigation re-sends the same signal
        uniq = sorted({(s["source_bank"], s["typology"], s["score_band"]) for s in d["signals"]})
        d = {"signals": [{"source_bank": b, "typology": t, "score_band": sb} for b, t, sb in uniq]}
    return {"call_id": r.call_id, "tool": r.tool.value, "data": d}


def build_messages(f: Findings, feedback: str | None = None, previous: str | None = None) -> list[Message]:
    findings = {
        "risk_score": f.risk.score, "risk_level": f.risk.level.value,
        "typologies": {t: {"why": why, "call_id": f.risk.fired_call_ids[t]} for t, why in f.risk.fired.items()},
        "action": f.action.value,
        "holds": [h.model_dump(mode="json") for h in f.holds],
        "playbook_ids": sorted(playbooks.by_id()),
    }
    user = ("TOOL OUTPUTS:\n" + json.dumps([_compact(r) for r in f.results], ensure_ascii=False, separators=(",", ":"))
            + "\n\nCODE FINDINGS:\n" + json.dumps(findings, separators=(",", ":"))
            + f"\n\nAlert account: {f.alert_account}. Return the JSON object.")
    msgs: list[Message] = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]
    if feedback and previous:
        msgs += [{"role": "assistant", "content": previous[:6000]},
                 {"role": "user", "content": "The verifier rejected these claims:\n" + feedback
                  + "\nFix them (use placeholders, cite the right tool calls) and return the full JSON again."}]
    return msgs


def coerce(raw: object, f: Findings) -> dict:
    """Accept common small-model shapes. Fields code owns (typologies, action) are filled from code."""
    if isinstance(raw, list):
        raw = {"claims": raw}
    if not isinstance(raw, dict):
        raise ValueError("narrative must be a JSON object")
    if "claims" not in raw and {"id", "text"} <= set(raw):
        raw = {"claims": [raw]}
    claims = []
    for i, c in enumerate(raw.get("claims") or []):
        if not isinstance(c, dict):
            continue
        c = {k: c.get(k) for k in ("id", "kind", "text", "refs", "typology") if k in c}
        c.setdefault("id", f"c{i + 1}")
        c["kind"] = str(c.get("kind") or "context").lower()
        if isinstance(c.get("refs"), str):
            c["refs"] = [c["refs"]]
        if c["kind"] != "typology":
            c["typology"] = None
        claims.append(c)
    ids = [c["id"] for c in claims]
    pa = raw.get("proposed_action") if isinstance(raw.get("proposed_action"), dict) else {}
    rationale = [x for x in (pa.get("rationale_claim_ids") or []) if x in ids] or ids[:3]
    return {
        "typologies": list(f.risk.fired),
        "claims": claims,
        "proposed_action": {"type": f.action.value, "target_accounts": [h.account for h in f.holds],
                            "rationale_claim_ids": rationale},
        "open_questions": [q for q in (raw.get("open_questions") or []) if isinstance(q, str)][:6],
        "disagreement": raw.get("disagreement") if isinstance(raw.get("disagreement"), str) else None,
    }


def narrate_llm(llm: LLM, f: Findings, feedback: str | None = None, previous: str | None = None,
                attempt: int = 1) -> tuple[AgentOutput | None, str, list[str]]:
    """Returns (output or None, raw text, errors). None means fall back to the template.

    One schema-repair retry inside; content problems are left to the verifier loop.
    """
    msgs = build_messages(f, feedback, previous)
    errors: list[str] = []
    text = ""
    for repair in range(2):
        try:
            resp = llm.complete(msgs, purpose=f"narrate:{attempt}" + (":repair" if repair else ""))
        except LLMError as e:
            return None, text, errors + [str(e)]
        text = resp.text
        try:
            return AgentOutput.model_validate(coerce(extract_json(text), f)), text, errors
        except (ValueError, ValidationError) as e:
            msg = str(e)[:400]
            errors.append(f"narrative did not match schema: {msg}")
            msgs = msgs + [{"role": "assistant", "content": text[:6000]},
                           {"role": "user", "content": f"That JSON was invalid: {msg}. Return the full JSON object again."}]
    return None, text, errors


# ---------------------------------------------------------------- deterministic template


def narrate_template(f: Findings) -> AgentOutput:
    claims: list[Claim] = []

    def add(kind: ClaimKind, text: str, refs: list[str], typology: Typology | None = None) -> str:
        cid = f"c{len(claims) + 1}"
        claims.append(Claim(id=cid, kind=kind, text=text, refs=refs, typology=typology))
        return cid

    acct = f.alert_account
    prof = f.first(ToolName.ACCOUNT_PROFILE, acct)
    fan = f.first(ToolName.FANOUT_CHECK, acct)
    dor = f.first(ToolName.DORMANT_INFLOW_CHECK, acct)
    tr = f.first(ToolName.TRACE_FUNDS, acct)
    dev = f.first(ToolName.DEVICE_LINKS, acct)
    inf = f.first(ToolName.INFLOW_PATTERN, acct)
    sim = f.first(ToolName.SIMILAR_CASES)
    hold = f.first(ToolName.HOLD_CALCULATOR, acct)
    sig = f.first(ToolName.SIGNAL_LOOKUP, acct)
    fired = {Typology(t) for t in f.risk.fired}
    rationale: list[str] = []

    if prof:
        add(ClaimKind.CONTEXT, f"{{{{{prof.call_id}.account}}}} was opened {{{{{prof.call_id}.age_days}}}} days ago and "
            f"holds {{{{{prof.call_id}.current_balance_paise}}}} now", [prof.call_id])
    if sig and sig.data.signals:
        rationale.append(add(ClaimKind.CONTEXT, f"Another bank already flagged this account on the shared ledger "
                             f"({{{{{sig.call_id}.signals.0.source_bank}}}}, {{{{{sig.call_id}.signals.0.typology}}}})",
                             [sig.call_id]))
    numeric_for = {
        Typology.FANOUT: (fan, "{{%s.account}} sent {{%s.total_out_paise}} to {{%s.distinct_recipients}} accounts "
                               "within {{%s.window_min}} minutes"),
        Typology.DORMANT_INFLOW: (dor, "It received {{%s.inflow_paise}} after {{%s.days_since_prior_activity}} days "
                                       "without activity"),
        Typology.RAPID_PASS_THROUGH: (tr, "{{%s.total_traced_paise}} of the {{%s.root_tainted_paise}} received "
                                          "moved onward within minutes"),
        Typology.MULE_RING_SHARED_DEVICE: (dev, "{{%s.shared_account_count}} other accounts of this bank use the "
                                                "same device"),
        Typology.STRUCTURING: (inf, "{{%s.near_threshold_count}} inflows sat just under {{%s.threshold_paise}} "
                                    "within {{%s.window_hours}} hours"),
        Typology.CIRCULAR_FLOW: (tr, "Funds returned to {{%s.root_account}} through intermediaries"),
    }
    for t in [t for t in Typology if t in fired]:
        res, tmpl = numeric_for[t]
        if res is None:
            continue
        rationale.append(add(ClaimKind.NUMERIC, tmpl.replace("%s", res.call_id), [res.call_id]))
        pb = playbooks.load()[t][0]
        rationale.append(add(ClaimKind.TYPOLOGY, f"This matches the playbook pattern: {pb.title.lower()}",
                             [res.call_id, f"pb:{pb.playbook_id}"], t))
    if tr:
        exits = sorted({p.exits_to_bank.value for p in tr.data.paths
                        if p.truncated_reason is TruncatedReason.BANK_BOUNDARY and p.exits_to_bank})
        if exits:
            add(ClaimKind.CONTEXT, "The money trail leaves this bank towards " + " and ".join(exits)
                + ", which this bank cannot see further", [tr.call_id])
    if sim and sim.data.cases:
        top = sim.data.cases[0]
        add(ClaimKind.CONTEXT, f"The closest past case {{{{{sim.call_id}.cases.0.case_id}}}} ended as "
            f"{{{{{sim.call_id}.cases.0.outcome}}}}", [sim.call_id, f"case:{top.case_id}"])
    targets: list[str] = []
    if f.action is ActionType.REQUEST_PARTIAL_HOLD:
        own = [h for h in f.holds if h.account == acct]
        if own and hold:
            rationale.append(add(ClaimKind.RECOMMENDATION,
                                 f"Request a partial hold of {{{{{hold.call_id}.hold_amount_paise}}}} on this account, "
                                 f"leaving {{{{{hold.call_id}.innocent_balance_paise}}}} usable", [hold.call_id]))
        others = [h for h in f.holds if h.account != acct]
        if others and tr:
            banks = sorted({h.bank_id.value for h in others})
            rationale.append(add(ClaimKind.RECOMMENDATION, "Ask " + " and ".join(banks)
                                 + " to hold only the traced amounts that reached their accounts", [tr.call_id]))
        targets = [h.account for h in f.holds]
    elif f.action is ActionType.ESCALATE:
        rationale.append(add(ClaimKind.RECOMMENDATION, "Escalate for a second review before any hold", [claims[0].refs[0]]
                             if claims else ["t1"]))
    else:
        rationale.append(add(ClaimKind.RECOMMENDATION, "No playbook pattern is met; dismiss with a note",
                             [claims[0].refs[0]] if claims else ["t1"]))
    if not rationale:
        rationale = [claims[0].id]
    questions = []
    if tr and any(p.exits_to_bank for p in tr.data.paths):
        questions.append("Have the receiving banks acknowledged the hold requests within the deadline?")
    if fan and fan.data.distinct_recipients:
        questions.append("Were the recipient accounts opened recently or linked to one device?")
    return AgentOutput(typologies=sorted(fired, key=lambda t: t.value), claims=claims,
                       proposed_action=ProposedAction(type=f.action, target_accounts=targets, rationale_claim_ids=rationale),
                       open_questions=questions[:6])


# ---------------------------------------------------------------- demo fault


def inject_fault(out: AgentOutput) -> tuple[AgentOutput, str | None]:
    """Replace the first amount placeholder with a wrong literal figure. Returns (output, claim id)."""
    for i, c in enumerate(out.claims):
        for cid, path in c.placeholders():
            if path.endswith("_paise"):
                bad = c.model_copy(update={"text": c.text.replace("{{%s.%s}}" % (cid, path), "₹4,20,00,000", 1),
                                           "kind": ClaimKind.CONTEXT if c.kind is ClaimKind.NUMERIC else c.kind})
                claims = list(out.claims)
                claims[i] = bad
                return out.model_copy(update={"claims": claims}), c.id
    return out, None
