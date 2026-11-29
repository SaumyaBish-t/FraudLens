"""End-to-end investigation of one alert -> InvestigationResult (+ extras for the UI).

1. planner + tools (agent loop)          4. narrative (model, else template) -> verify
2. evidence completion (code adds the    5. on failures: one regeneration with verifier feedback
   checks the score needs)                6. render, manifest, evidence Merkle root
3. risk score + action + holds (code)    7. optional auto-signal to next-hop banks (information only)
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fraudlens.agent import narrator, planner
from fraudlens.agent.llm_port import LLM
from fraudlens.agent.loop import AgentRun, Budget, investigate_tools
from fraudlens.contracts.claims import (
    ActionType,
    AgentOutput,
    HoldLine,
    InvestigationResult,
    Manifest,
    RecommendedAction,
    RenderedClaim,
    VerifierReport,
)
from fraudlens.contracts.common import CONTRACTS_VERSION, BankId, score_band_for
from fraudlens.contracts.crypto import canonical_json, merkle_root, sha256_hex, to_hashable
from fraudlens.contracts.tools import ToolCall, ToolName, ToolResult, TruncatedReason
from fraudlens.scoring import risk as risk_mod
from fraudlens.tools import Store, ToolCallError
from fraudlens.tools.base import TOOL_VERSION
from fraudlens.verifier.verify import VERIFIER_VERSION, VerifiedClaim, feedback, pass_rate, verify

HOLD_THRESHOLD = 0.70
ESCALATE_THRESHOLD = 0.40


@dataclass
class SignalSent:
    target_bank: str
    account: str
    signal_id: str | None
    error: str | None = None


@dataclass
class InvestigationBundle:
    result: InvestigationResult
    risk: risk_mod.RiskBreakdown
    run: AgentRun
    first_attempt: list[VerifiedClaim]
    fault_claim_id: str | None
    narrator_source: str  # "model" | "template"
    evidence_items: list[Any]
    signals_sent: list[SignalSent] = field(default_factory=list)
    narrator_errors: list[str] = field(default_factory=list)

    def extras(self) -> dict[str, Any]:
        r = self.risk
        return {
            "risk": {"score": r.score, "level": r.level.value, "fired": r.fired, "fired_call_ids": r.fired_call_ids,
                     "rule_score": r.rule_score, "case_score": r.case_score, "signal_bonus": r.signal_bonus,
                     "benign_discount": r.benign_discount},
            "narrator_source": self.narrator_source,
            "narrator_errors": self.narrator_errors,
            "fault_claim_id": self.fault_claim_id,
            "first_attempt": [{"claim_id": v.claim_id, "rendered": v.rendered, "passed": v.verdict.passed,
                               "messages": v.verdict.messages} for v in self.first_attempt],
            "llm_calls": [{"purpose": c.purpose, "provider": c.provider, "ok": c.ok, "latency_ms": c.latency_ms,
                           "prompt_tokens": c.prompt_tokens, "completion_tokens": c.completion_tokens}
                          for c in self.run.llm_calls],
            "tool_errors": [{"tool": e.call.tool.value, "message": e.message} for e in self.run.errors],
            "signals_sent": [s.__dict__ for s in self.signals_sent],
            "planner": {"used_default": self.run.used_default_plan, "attempts": self.run.outcome.attempts,
                        "reasoning": self.run.outcome.plan.reasoning},
        }


def _has(results: list[ToolResult], tool: ToolName, account: str) -> bool:
    for r in results:
        if r.tool is tool and getattr(r.data, "account", getattr(r.data, "root_account", None)) == account:
            return True
    return False


def complete_evidence(run: AgentRun) -> None:
    """Code-side checks the score and verifier rely on, added only if the planner skipped them."""
    runner = run.runner
    assert runner is not None
    acct = run.alert.account
    needed = [
        (ToolName.ACCOUNT_PROFILE, {"account": acct}),
        (ToolName.FANOUT_CHECK, {"account": acct, "window_min": 30}),
        (ToolName.DORMANT_INFLOW_CHECK, {"account": acct}),
        (ToolName.TRACE_FUNDS, {"account": acct, "depth": 3, "window_min": 60}),
        (ToolName.DEVICE_LINKS, {"account": acct}),
        (ToolName.INFLOW_PATTERN, {"account": acct}),
        (ToolName.SIMILAR_CASES, {"account": acct, "k": 3}),
        (ToolName.HOLD_CALCULATOR, {"account": acct}),
    ]
    if runner.ledger is not None:
        needed.append((ToolName.SIGNAL_LOOKUP, {"account": acct}))
    for tool, args in needed:
        if tool is ToolName.TRACE_FUNDS:
            # the score and holds need the standard trace (from the largest recent inflow), whatever the planner chose
            if not any(r.tool is tool and r.data.root_account == acct and not r.args.get("from_txn_id")
                       for r in runner.results):
                runner.call(ToolCall(tool=tool, args=args))
        elif not _has(runner.results, tool, acct):
            runner.call(ToolCall(tool=tool, args=args))


def best_trace(results: list[ToolResult], account: str) -> ToolResult | None:
    """Widest trace for the account (largest tainted root)."""
    ts = [r for r in results if r.tool is ToolName.TRACE_FUNDS and r.data.root_account == account]
    return max(ts, key=lambda r: (r.data.root_tainted_paise, -int(r.call_id[1:]))) if ts else None


def decide(results: list[ToolResult], alert_account: str, risk: risk_mod.RiskBreakdown) -> tuple[ActionType, list[HoldLine]]:
    if risk.score < ESCALATE_THRESHOLD:
        return ActionType.DISMISS, []
    if risk.score < HOLD_THRESHOLD:
        return ActionType.ESCALATE, []
    holds: list[HoldLine] = []
    for r in results:
        if r.tool is ToolName.HOLD_CALCULATOR and r.data.account == alert_account and r.data.hold_amount_paise > 0:
            holds.append(HoldLine(account=r.data.account, bank_id=r.data.bank_id,
                                  hold_amount_paise=r.data.hold_amount_paise, source_call_id=r.call_id))
            break
    trace = best_trace(results, alert_account)
    if trace:
        agg: dict[tuple[str, str], int] = {}
        for p in trace.data.paths:
            if p.truncated_reason is TruncatedReason.BANK_BOUNDARY and p.exits_to_bank:
                h = p.hops[-1]
                key = (h.to_account, p.exits_to_bank.value)
                agg[key] = agg.get(key, 0) + h.tainted_amount_paise
        for (acct, bank), amt in sorted(agg.items()):
            if amt > 0:
                holds.append(HoldLine(account=acct, bank_id=BankId(bank), hold_amount_paise=amt,
                                      source_call_id=trace.call_id))
    return (ActionType.REQUEST_PARTIAL_HOLD if holds else ActionType.ESCALATE), holds


def _narrate(llm: LLM | None, f: narrator.Findings, use_model: bool, fb: str | None, prev: str | None,
             attempt: int) -> tuple[AgentOutput, str, str, list[str]]:
    if use_model and llm is not None and (llm.providers or llm.mode == "replay"):
        out, raw, errs = narrator.narrate_llm(llm, f, fb, prev, attempt)
        if out is not None:
            return out, raw, "model", errs
        return narrator.narrate_template(f), "", "template", errs
    return narrator.narrate_template(f), "", "template", []


def investigate(store: Store, alert_id: str, llm: LLM, *, ledger=None, fault_inject: bool | None = None,
                budget: Budget | None = None, strict: bool = True, use_model_narrative: bool = True,
                auto_signal: str | None = None, signal_tau: float | None = None) -> InvestigationBundle:
    t0 = time.perf_counter()
    fault_inject = (os.environ.get("FAULT_INJECT", "0") == "1") if fault_inject is None else fault_inject
    n_logged = len(llm.log)
    run = investigate_tools(store, alert_id, llm, budget, ledger=ledger)
    complete_evidence(run)
    results = list(run.runner.results)  # type: ignore[union-attr]
    acct = run.alert.account
    acc = store.accounts[acct]
    profile = next(r for r in results if r.tool is ToolName.ACCOUNT_PROFILE and r.data.account == acct)
    sig = next((r for r in results if r.tool is ToolName.SIGNAL_LOOKUP), None)
    signal_seen = run.alert.auto_signal_received or bool(sig and sig.data.signals)
    risk = risk_mod.score(results, is_business=acc.kind in ("business", "current", "merchant"),
                          account_age_days=profile.data.age_days, signal_seen=signal_seen)
    action, holds = decide(results, acct, risk)
    f = narrator.Findings(alert_account=acct, results=results, risk=risk, action=action, holds=holds)
    case_ids = set(store.case_by_id)

    out, raw, source, nerrs = _narrate(llm, f, use_model_narrative, None, None, 1)
    fault_id = None
    if fault_inject:
        out, fault_id = narrator.inject_fault(out)
    first = verify(out, results, case_ids, holds, strict)
    final, attempts = first, 1
    if any(not v.verdict.passed for v in first):
        out2, raw2, source2, nerrs2 = _narrate(llm, f, use_model_narrative and source == "model", feedback(first),
                                               raw or json.dumps(out.model_dump(mode="json")), 2)
        second = verify(out2, results, case_ids, holds, strict)
        if pass_rate(second) >= pass_rate(first):
            out, final, source = out2, second, source2
        nerrs += nerrs2
        attempts = 2

    run.llm_calls = list(llm.log[n_logged:])
    verdict_by_id = {v.claim_id: v for v in final}
    rendered = [RenderedClaim(claim=c, rendered_text=verdict_by_id[c.id].rendered, verified=verdict_by_id[c.id].verdict.passed)
                for c in out.claims]
    narrative = " ".join(rc.rendered_text.rstrip(".") + "." for rc in rendered if rc.verified)
    rationale = [cid for cid in out.proposed_action.rationale_claim_ids if verdict_by_id.get(cid) and verdict_by_id[cid].verdict.passed]
    if not rationale:
        rationale = [rc.claim.id for rc in rendered if rc.verified][:1] or [out.claims[0].id]

    evidence_items = [to_hashable(json.loads(r.model_dump_json())) for r in results]
    evidence_items.append(to_hashable(json.loads(out.model_dump_json())))
    manifest = Manifest(
        contracts_version=CONTRACTS_VERSION,
        model_provider=_provider(run, source),
        model_id=_model(run, source),
        prompt_template_hash=sha256_hex((planner.PROMPT_HASH + narrator.PROMPT_HASH).encode()),
        tool_versions={t.value: TOOL_VERSION for t in ToolName},
        data_snapshot_hash=store.snapshot_hash,
        verifier_version=VERIFIER_VERSION,
        evidence_merkle_root=merkle_root(evidence_items),
        created_at=datetime.now(timezone.utc).replace(microsecond=0),
        fault_injected=bool(fault_id),
    )
    model_types = set(out.typologies)
    code_types = sorted({t for t in risk.fired}, key=str)
    disagreement = out.disagreement
    extra = sorted(t.value for t in model_types if t.value not in risk.fired)
    if extra and source == "model":
        disagreement = (disagreement + " " if disagreement else "") + f"Model also suggested {', '.join(extra)} (not entailed)."
    result = InvestigationResult(
        alert_id=run.alert.alert_id, bank_id=run.alert.bank_id, risk_score=risk.score, risk_level=risk.level,
        typologies=code_types, claims=rendered, narrative=narrative,
        recommended_action=RecommendedAction(type=action, holds=holds, rationale_claim_ids=rationale),
        open_questions=out.open_questions, disagreement=disagreement, tool_calls=results,
        verifier=VerifierReport(verifier_version=VERIFIER_VERSION, strict=strict, attempts=attempts,
                                first_pass_rate=pass_rate(first), final_pass_rate=pass_rate(final),
                                verdicts=[v.verdict for v in final]),
        manifest=manifest, used_default_plan=run.used_default_plan,
    )
    bundle = InvestigationBundle(result=result, risk=risk, run=run, first_attempt=first, fault_claim_id=fault_id,
                                 narrator_source=source, evidence_items=evidence_items, narrator_errors=nerrs)
    mode = auto_signal or os.environ.get("AUTO_SIGNAL", "threshold")
    tau = signal_tau if signal_tau is not None else float(os.environ.get("AUTO_SIGNAL_TAU", "0.70"))
    if ledger is not None and mode == "threshold" and risk.score >= tau:
        bundle.signals_sent = auto_signal_next_hops(store, ledger, run.alert.bank_id, result, risk)
    run.elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return bundle


def auto_signal_next_hops(store: Store, ledger, bank: BankId, result: InvestigationResult,
                          risk: risk_mod.RiskBreakdown) -> list[SignalSent]:
    """Information-only signals (fingerprint + typology + score band) to banks the trail exits to."""
    from fraudlens.ledger_client import LedgerRejected, LedgerUnavailable, account_fingerprint

    fired = [t.value for t in result.typologies]
    typology = max(fired, key=lambda t: (risk_mod.WEIGHTS.get(t, 0), t)) if fired else "RAPID_PASS_THROUGH"
    band = score_band_for(risk.score).value
    sent = []
    for h in result.recommended_action.holds:
        if h.bank_id == bank:
            continue
        try:
            r = ledger.share_signal(bank, f"system:{bank.value}MSP", h.bank_id, account_fingerprint(store, h.account),
                                    typology, band)
            sent.append(SignalSent(h.bank_id.value, h.account, r.get("signal_id")))
        except (LedgerUnavailable, LedgerRejected) as e:
            sent.append(SignalSent(h.bank_id.value, h.account, None, str(e)))
    return sent


def _provider(run: AgentRun, source: str) -> str:
    if source == "template" and not any(c.ok for c in run.llm_calls):
        return "none"
    ok = [c for c in run.llm_calls if c.ok]
    p = ok[-1].provider if ok else "none"
    return p if p in ("nim", "cloudflare", "replay") else "none"


def _model(run: AgentRun, source: str) -> str:
    ok = [c for c in run.llm_calls if c.ok]
    return (ok[-1].model or "unknown") if ok else ("template" if source == "template" else "none")


def manifest_hash(result: InvestigationResult) -> str:
    return sha256_hex(canonical_json(to_hashable(json.loads(result.manifest.model_dump_json()))))
