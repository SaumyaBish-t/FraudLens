"""Agent output, claims, verifier report and the final investigation result.

Numbers by reference
--------------------
Claim text is a template. Values come only from placeholders::

    {{t2.total_out_paise}}          -> FanoutResult.total_out_paise of tool call t2
    {{t5.paths.0.hops.1.to_account}} -> list indices are plain integers

The renderer formats fields ending in ``_paise`` as rupees (₹12,34,567.00). In strict
mode a number written as text passes only if it equals a value in the cited tool outputs
(see fraudlens/verifier/verify.py:unverified_literals); placeholders remain preferred.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .common import (
    AccountToken,
    AlertId,
    BankId,
    CallId,
    ClaimId,
    Frozen,
    Paise,
    RiskLevel,
    Sha256Hex,
    Typology,
    UtcDatetime,
    risk_level_for,
)
from .tools import ToolCall, ToolResult

PLACEHOLDER_RE = re.compile(r"\{\{(t\d+)\.([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*)\}\}")
EVIDENCE_REF_RE = re.compile(r"^(t\d+|case:C-\d{4,6}|pb:PB-[A-Z_]+-\d{2})$")
# Anything number-like that must not appear outside placeholders in strict mode.
LITERAL_NUMBER_RE = re.compile(r"[0-9₹%]")


def strip_placeholders(text: str) -> str:
    return PLACEHOLDER_RE.sub("", text)


# ---------------------------------------------------------------- planner (LLM step 1)


class PlannerOutput(Frozen):
    """JSON plan from the model. Invalid twice -> default tool sequence for the alert type."""

    calls: list[ToolCall] = Field(min_length=1, max_length=12)
    reasoning: str = Field(default="", max_length=600)


# ---------------------------------------------------------------- narrative (LLM step 2)


class ClaimKind(StrEnum):
    NUMERIC = "numeric"  # states a quantity; must contain >= 1 placeholder
    TYPOLOGY = "typology"  # asserts a typology; must cite a tool whose rule fired
    CONTEXT = "context"  # profile / history / similar-case statement
    RECOMMENDATION = "recommendation"


class Claim(Frozen):
    id: ClaimId
    kind: ClaimKind
    text: str = Field(min_length=1, max_length=400)
    refs: list[str] = Field(min_length=1)
    typology: Typology | None = None  # required when kind == typology

    @field_validator("refs")
    @classmethod
    def _refs_well_formed(cls, refs: list[str]) -> list[str]:
        bad = [r for r in refs if not EVIDENCE_REF_RE.match(r)]
        if bad:
            raise ValueError(f"malformed evidence refs: {bad}")
        return refs

    @model_validator(mode="after")
    def _kind_rules(self) -> Claim:
        if self.kind is ClaimKind.TYPOLOGY and self.typology is None:
            raise ValueError("typology claims must set 'typology'")
        if self.kind is ClaimKind.NUMERIC and not PLACEHOLDER_RE.search(self.text):
            raise ValueError("numeric claims must contain at least one {{tN.field}} placeholder")
        return self

    def placeholders(self) -> list[tuple[str, str]]:
        return PLACEHOLDER_RE.findall(self.text)


class ActionType(StrEnum):
    DISMISS = "dismiss"
    ESCALATE = "escalate"
    REQUEST_PARTIAL_HOLD = "request_partial_hold"


class ProposedAction(Frozen):
    """What the model suggests. Amounts are NOT set by the model."""

    type: ActionType
    target_accounts: list[AccountToken] = Field(default_factory=list)
    rationale_claim_ids: list[ClaimId] = Field(min_length=1)


class AgentOutput(Frozen):
    """Raw structured output of the narrative step, before rendering and verification."""

    typologies: list[Typology]
    claims: list[Claim] = Field(min_length=1, max_length=20)
    proposed_action: ProposedAction
    open_questions: list[str] = Field(default_factory=list, max_length=6)
    disagreement: str | None = Field(default=None, max_length=400)  # model may disagree with the code score

    @model_validator(mode="after")
    def _ids_unique_and_linked(self) -> AgentOutput:
        ids = [c.id for c in self.claims]
        if len(ids) != len(set(ids)):
            raise ValueError("claim ids must be unique")
        missing = set(self.proposed_action.rationale_claim_ids) - set(ids)
        if missing:
            raise ValueError(f"rationale cites unknown claims: {sorted(missing)}")
        return self


# ---------------------------------------------------------------- verifier


class VerifierCheck(StrEnum):
    HAS_REFS = "has_refs"  # 1. every claim cites >= 1 ref
    REFS_RESOLVE = "refs_resolve"  # 2. tool call in this run / case or playbook exists
    PLACEHOLDERS_RESOLVE = "placeholders_resolve"  # 3. every {{tN.path}} resolves
    NO_LITERAL_NUMBERS = "no_literal_numbers"  # 3b. strict mode
    TYPOLOGY_ENTAILED = "typology_entailed"  # 4. rule fired in a cited tool output
    HOLD_AMOUNT_MATCHES = "hold_amount_matches"  # 5. action amount == hold_calculator


class ClaimVerdict(Frozen):
    claim_id: ClaimId
    passed: bool
    failed_checks: list[VerifierCheck] = Field(default_factory=list)
    messages: list[str] = Field(default_factory=list)


class VerifierReport(Frozen):
    verifier_version: str
    strict: bool
    attempts: int = Field(ge=1, le=2)  # 1 = first pass; 2 = after one regeneration
    first_pass_rate: float = Field(ge=0, le=1)
    final_pass_rate: float = Field(ge=0, le=1)
    verdicts: list[ClaimVerdict]


# ---------------------------------------------------------------- final result


class RenderedClaim(Frozen):
    claim: Claim
    rendered_text: str
    verified: bool  # False -> UI greys it out as "unverified"


class HoldLine(Frozen):
    account: AccountToken
    bank_id: BankId
    hold_amount_paise: Paise  # copied from hold_calculator, never from the model
    source_call_id: CallId


class RecommendedAction(Frozen):
    type: ActionType
    holds: list[HoldLine] = Field(default_factory=list)
    rationale_claim_ids: list[ClaimId]


class Manifest(Frozen):
    """Reproducibility manifest. Its canonical-JSON hash is anchored on-chain."""

    contracts_version: str
    model_provider: Literal["nim", "cloudflare", "replay", "none"]
    model_id: str
    prompt_template_hash: Sha256Hex
    tool_versions: dict[str, str]
    data_snapshot_hash: Sha256Hex
    verifier_version: str
    evidence_merkle_root: Sha256Hex
    created_at: UtcDatetime
    fault_injected: bool = False


class InvestigationResult(Frozen):
    alert_id: AlertId
    bank_id: BankId
    risk_score: float = Field(ge=0, le=1)  # computed by fraudlens.scoring
    risk_level: RiskLevel
    typologies: list[Typology]
    claims: list[RenderedClaim]
    narrative: str
    recommended_action: RecommendedAction
    open_questions: list[str]
    disagreement: str | None
    tool_calls: list[ToolResult]
    verifier: VerifierReport
    manifest: Manifest
    used_default_plan: bool = False

    @model_validator(mode="after")
    def _level_matches_score(self) -> InvestigationResult:
        if self.risk_level is not risk_level_for(self.risk_score):
            raise ValueError("risk_level must equal risk_level_for(risk_score)")
        return self
