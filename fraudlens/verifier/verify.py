"""Citation verifier. Deterministic checks on every claim (see docs/contracts.md section 4)."""

from __future__ import annotations

from dataclasses import dataclass

from fraudlens.contracts.claims import (
    EVIDENCE_REF_RE,
    LITERAL_NUMBER_RE,
    ActionType,
    AgentOutput,
    ClaimKind,
    ClaimVerdict,
    HoldLine,
    VerifierCheck,
    strip_placeholders,
)
from fraudlens.contracts.tools import ToolName, ToolResult
from fraudlens.retrieval import playbooks
from fraudlens.verifier import entailment
from fraudlens.verifier.render import Resolver, render

VERIFIER_VERSION = "0.1.0"
HOLD_FIELDS = ("hold_amount_paise", "tainted_amount_paise")


@dataclass
class VerifiedClaim:
    claim_id: str
    rendered: str
    verdict: ClaimVerdict


def verify(out: AgentOutput, results: list[ToolResult], case_ids: set[str], holds: list[HoldLine],
           strict: bool = True) -> list[VerifiedClaim]:
    resolver = Resolver(results)
    pb_ids = set(playbooks.by_id())
    by_id = {r.call_id: r for r in results}
    hold_amounts = {h.hold_amount_paise for h in holds}
    rationale = set(out.proposed_action.rationale_claim_ids)
    out_list: list[VerifiedClaim] = []
    for c in out.claims:
        failed: list[VerifierCheck] = []
        msgs: list[str] = []
        # 1. has refs
        if not c.refs:
            failed.append(VerifierCheck.HAS_REFS)
            msgs.append("claim cites nothing")
        # 2. refs resolve
        bad = []
        for r in c.refs:
            if not EVIDENCE_REF_RE.match(r):
                bad.append(r)
            elif r.startswith("t") and r not in by_id:
                bad.append(r)
            elif r.startswith("case:") and r[5:] not in case_ids:
                bad.append(r)
            elif r.startswith("pb:") and r[3:] not in pb_ids:
                bad.append(r)
        if bad:
            failed.append(VerifierCheck.REFS_RESOLVE)
            msgs.append(f"unknown evidence: {', '.join(bad)}")
        # 3. placeholders resolve, and only from cited tool calls
        rendered, errs = render(c, resolver)
        uncited = sorted({cid for cid, _ in c.placeholders() if cid not in c.refs})
        if uncited:
            errs.append(f"placeholder uses {', '.join(uncited)} which the claim does not cite")
        if errs:
            failed.append(VerifierCheck.PLACEHOLDERS_RESOLVE)
            msgs.extend(errs)
        # 3b. strict: numbers only via placeholders
        if strict and LITERAL_NUMBER_RE.search(strip_placeholders(c.text)):
            failed.append(VerifierCheck.NO_LITERAL_NUMBERS)
            msgs.append("number written as text instead of a {{tN.field}} placeholder")
        # 4. typology entailment
        if c.kind is ClaimKind.TYPOLOGY and c.typology is not None:
            cited = [by_id[r] for r in c.refs if r in by_id]
            ok, why, _ = entailment.check(c.typology, cited)
            if not ok:
                failed.append(VerifierCheck.TYPOLOGY_ENTAILED)
                msgs.append(f"{c.typology.value} not supported by cited outputs: {why}")
        # 5. hold amounts must be the code-computed ones
        if c.kind is ClaimKind.RECOMMENDATION and out.proposed_action.type is ActionType.REQUEST_PARTIAL_HOLD:
            amounts = []
            for cid, path in c.placeholders():
                if path.split(".")[-1] in HOLD_FIELDS and cid in by_id:
                    try:
                        amounts.append(resolver.resolve(cid, path)[0])
                    except KeyError:
                        pass
            wrong = [a for a in amounts if a not in hold_amounts]
            if (c.id in rationale and not amounts and not holds) or wrong:
                failed.append(VerifierCheck.HOLD_AMOUNT_MATCHES)
                msgs.append("hold amount does not match the hold calculator / trace" if wrong
                            else "partial hold recommended but no hold amount computed")
        out_list.append(VerifiedClaim(c.id, rendered, ClaimVerdict(claim_id=c.id, passed=not failed,
                                                                   failed_checks=failed, messages=msgs)))
    return out_list


def pass_rate(vs: list[VerifiedClaim]) -> float:
    return round(sum(v.verdict.passed for v in vs) / len(vs), 4) if vs else 0.0


def feedback(vs: list[VerifiedClaim]) -> str:
    lines = [f"- {v.claim_id}: {'; '.join(v.verdict.messages)}" for v in vs if not v.verdict.passed]
    return "\n".join(lines)


def tool_of(results: list[ToolResult], name: ToolName) -> list[ToolResult]:
    return [r for r in results if r.tool is name]
