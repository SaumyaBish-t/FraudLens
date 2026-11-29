"""Deterministic risk score (0..1). Code owns it; the model may only state disagreement.

score = clamp(0.75 * rule_score * benign_discount + 0.25 * case_score + signal_bonus)
  rule_score     = 1 - Π(1 - w_t) over typologies entailed by the run's tool outputs
  benign_discount= 0.6 for long-standing business accounts (payroll, trading) else 1.0
  case_score     = similarity-weighted share of confirmed-fraud cases among the top-k similar cases
  signal_bonus   = 0.15 if another bank already signalled this account (auto or analyst)
"""

from __future__ import annotations

from dataclasses import dataclass, field

from fraudlens.contracts.common import RiskLevel, Typology, risk_level_for
from fraudlens.contracts.tools import ToolName, ToolResult
from fraudlens.verifier import entailment

WEIGHTS: dict[Typology, float] = {
    Typology.FANOUT: 0.55,
    Typology.DORMANT_INFLOW: 0.45,
    Typology.RAPID_PASS_THROUGH: 0.50,
    Typology.CIRCULAR_FLOW: 0.45,
    Typology.STRUCTURING: 0.50,
    Typology.MULE_RING_SHARED_DEVICE: 0.50,
}
SIGNAL_BONUS = 0.15
BENIGN_DISCOUNT = 0.6


@dataclass
class RiskBreakdown:
    score: float
    level: RiskLevel
    fired: dict[str, str] = field(default_factory=dict)  # typology -> explanation
    fired_call_ids: dict[str, str] = field(default_factory=dict)
    rule_score: float = 0.0
    case_score: float = 0.0
    signal_bonus: float = 0.0
    benign_discount: float = 1.0


def score(results: list[ToolResult], *, is_business: bool, account_age_days: int, signal_seen: bool) -> RiskBreakdown:
    f = entailment.fired(results)
    miss = 1.0
    for t in f:
        miss *= 1 - WEIGHTS[t]
    rule = 1 - miss
    discount = BENIGN_DISCOUNT if (is_business and account_age_days > 365) else 1.0
    case = 0.0
    sims = [r for r in results if r.tool is ToolName.SIMILAR_CASES]
    if sims:
        cases = sims[-1].data.cases
        total = sum(c.similarity for c in cases) or 1.0
        case = sum(c.similarity for c in cases if c.outcome == "confirmed_fraud") / total
    bonus = SIGNAL_BONUS if signal_seen else 0.0
    s = round(max(0.0, min(1.0, 0.75 * rule * discount + 0.25 * case + bonus)), 3)
    return RiskBreakdown(score=s, level=risk_level_for(s), fired={t.value: why for t, (why, _) in f.items()},
                         fired_call_ids={t.value: cid for t, (_, cid) in f.items()}, rule_score=round(rule, 3),
                         case_score=round(case, 3), signal_bonus=bonus, benign_discount=discount)
