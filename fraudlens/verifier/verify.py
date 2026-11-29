"""Citation verifier. Deterministic checks on every claim (see docs/contracts.md section 4)."""

from __future__ import annotations

import re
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
        # 3b. strict: a number written as text must equal a value in the outputs this claim cites
        if strict:
            cited = [by_id[r] for r in c.refs if r in by_id]
            bad_nums = unverified_literals(strip_placeholders(c.text), cited)
            if bad_nums:
                failed.append(VerifierCheck.NO_LITERAL_NUMBERS)
                msgs.append(f"number(s) {', '.join(bad_nums)} not found in the cited tool output; use a {{{{tN.field}}}} placeholder")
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


_RUPEE_RE = re.compile(r"₹\s?([0-9][0-9,]*(?:\.[0-9]+)?)")
_NUM_RE = re.compile(r"(?<![A-Za-z_])([0-9][0-9,]*(?:\.[0-9]+)?)(\s?%)?")


def _cited_values(results: list[ToolResult]) -> tuple[set[str], set[int], list[float]]:
    """Strings, paise amounts and plain numbers present in the cited tool outputs."""
    strings: set[str] = set()
    paise: set[int] = set()
    nums: list[float] = []

    def walk(v, key: str = "") -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                walk(x, k)
        elif isinstance(v, list):
            for x in v:
                walk(x, key)
        elif isinstance(v, bool) or v is None:
            return
        elif isinstance(v, (int, float)):
            nums.append(float(v))
            if key.endswith("_paise"):
                paise.add(int(v))
            if key in ("share", "similarity", "traced_share"):
                nums.append(round(float(v) * 100, 2))
        elif isinstance(v, str):
            if any(ch.isdigit() for ch in v):
                strings.add(v)

    for r in results:
        walk(r.data.model_dump(mode="json"))
    return strings, paise, nums


def unverified_literals(text: str, cited: list[ToolResult]) -> list[str]:
    """Numbers in claim text that do not match any value in the cited outputs."""
    if not LITERAL_NUMBER_RE.search(text):
        return []
    strings, paise, nums = _cited_values(cited)
    for s in sorted(strings, key=len, reverse=True):  # account tokens, txn ids, dates quoted verbatim
        text = text.replace(s, " ")
    bad: list[str] = []
    for m in _RUPEE_RE.finditer(text):
        amount = round(float(m.group(1).replace(",", "")) * 100)
        if amount not in paise and not any(abs(amount - p) < 100 for p in paise):  # allow whole-rupee rounding
            bad.append(m.group(0).strip())
    text = _RUPEE_RE.sub(" ", text)
    for m in _NUM_RE.finditer(text):
        n = float(m.group(1).replace(",", ""))
        if not any(abs(n - x) < 0.005 for x in nums):
            bad.append(m.group(0).strip())
    return bad


def pass_rate(vs: list[VerifiedClaim]) -> float:
    return round(sum(v.verdict.passed for v in vs) / len(vs), 4) if vs else 0.0


def feedback(vs: list[VerifiedClaim]) -> str:
    lines = [f"- {v.claim_id}: {'; '.join(v.verdict.messages)}" for v in vs if not v.verdict.passed]
    return "\n".join(lines)


def tool_of(results: list[ToolResult], name: ToolName) -> list[ToolResult]:
    return [r for r in results if r.tool is name]
