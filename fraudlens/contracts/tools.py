"""Tool I/O contracts. Every tool is read-only and bank-scoped.

The agent sees each tool result as a ``ToolResult`` envelope. Claims cite results by
``call_id`` and reference values with ``{{<call_id>.<dot.path>}}`` placeholders that
resolve against ``ToolResult.data`` (see claims.py).

Untrusted free text (transaction remarks, customer notes) only ever appears inside
``UntrustedText`` objects so prompts can quote it, never execute it.
"""

from __future__ import annotations

from datetime import date
from enum import StrEnum
from typing import Any, Literal

from pydantic import Field, model_validator

from .common import (
    AccountToken,
    AlertId,
    BankId,
    CallId,
    CaseId,
    Channel,
    Frozen,
    Paise,
    PlaybookId,
    ScoreBand,
    Sha256Hex,
    Typology,
    UtcDatetime,
)


class UntrustedText(Frozen):
    """Free text from customers or counterparties. Data, never instructions."""

    untrusted_text: str = Field(max_length=500)


class ToolName(StrEnum):
    GET_ALERT = "get_alert"
    ACCOUNT_PROFILE = "account_profile"
    FANOUT_CHECK = "fanout_check"
    DORMANT_INFLOW_CHECK = "dormant_inflow_check"
    TRACE_FUNDS = "trace_funds"
    SIMILAR_CASES = "similar_cases"
    PLAYBOOK = "playbook"
    HOLD_CALCULATOR = "hold_calculator"
    SIGNAL_LOOKUP = "signal_lookup"
    DEVICE_LINKS = "device_links"
    INFLOW_PATTERN = "inflow_pattern"


# ---------------------------------------------------------------- alert


class Alert(Frozen):
    alert_id: AlertId
    bank_id: BankId
    account: AccountToken
    rule_id: str = Field(pattern=r"^R-[A-Z_]+-\d{2}$")
    rule_name: str
    triggered_at: UtcDatetime
    trigger_txn_ids: list[str] = Field(default_factory=list)
    auto_signal_received: bool = False  # set when an upstream bank's signal matched


# ---------------------------------------------------------------- per-tool data


class AccountProfile(Frozen):
    account: AccountToken
    bank_id: BankId
    opened_on: date
    age_days: int = Field(ge=0)
    avg_monthly_inflow_paise: Paise
    avg_monthly_outflow_paise: Paise
    txn_count_90d: int = Field(ge=0)
    last_activity_at: UtcDatetime | None
    dormant: bool
    current_balance_paise: Paise


class Transfer(Frozen):
    txn_id: str
    from_account: AccountToken
    to_account: AccountToken
    to_bank_id: BankId
    amount_paise: Paise
    ts: UtcDatetime
    channel: Channel
    remark: UntrustedText | None = None


class FanoutResult(Frozen):
    account: AccountToken
    window_min: int = Field(gt=0)
    distinct_recipients: int = Field(ge=0)
    total_out_paise: Paise
    velocity_per_min: float = Field(ge=0)
    first_ts: UtcDatetime | None
    last_ts: UtcDatetime | None
    transfers: list[Transfer]


class DormantInflowResult(Frozen):
    account: AccountToken
    window_hours: int = Field(gt=0)
    inflow_paise: Paise
    baseline_daily_avg_paise: Paise
    ratio_to_baseline: float = Field(ge=0)
    days_since_prior_activity: int | None


class TruncatedReason(StrEnum):
    DEPTH = "depth"
    WINDOW = "window"
    BANK_BOUNDARY = "bank_boundary"  # next hop is at another bank: this bank cannot see further
    NO_OUTFLOW = "no_outflow"


class Hop(Frozen):
    txn_id: str
    from_account: AccountToken
    to_account: AccountToken
    to_bank_id: BankId
    amount_paise: Paise
    tainted_amount_paise: Paise  # pro-rata taint carried by this transfer
    share: float = Field(ge=0, le=1)  # tainted_amount / root tainted amount
    ts: UtcDatetime


class TracePath(Frozen):
    hops: list[Hop] = Field(min_length=1)
    terminal_account: AccountToken
    exits_to_bank: BankId | None  # set when truncated at a bank boundary
    truncated_reason: TruncatedReason | None


class TraceResult(Frozen):
    root_account: AccountToken
    root_txn_id: str
    root_ts: UtcDatetime
    depth: int = Field(ge=1, le=6)
    window_min: int = Field(gt=0)
    taint_rule: Literal["pro_rata"] = "pro_rata"
    root_tainted_paise: Paise
    total_traced_paise: Paise
    paths: list[TracePath]


class SimilarCase(Frozen):
    case_id: CaseId
    similarity: float = Field(ge=0, le=1)
    typologies: list[Typology]
    outcome: Literal["confirmed_fraud", "false_positive", "inconclusive"]
    summary: str


class SimilarCasesResult(Frozen):
    k: int = Field(gt=0)
    cases: list[SimilarCase]


class PlaybookRule(Frozen):
    playbook_id: PlaybookId
    typology: Typology
    title: str
    text: str
    thresholds: dict[str, float]  # e.g. {"min_distinct_recipients": 5, "window_min": 30}


class PlaybookResult(Frozen):
    typology: Typology
    rules: list[PlaybookRule]


class HoldCalculation(Frozen):
    """Code-computed hold. hold = min(traced, balance); innocent = balance - hold."""

    account: AccountToken
    bank_id: BankId
    traced_paise: Paise
    balance_paise: Paise
    hold_amount_paise: Paise
    innocent_balance_paise: Paise


class SignalView(Frozen):
    """A cross-bank signal as visible to the querying bank (no PII, no amount)."""

    signal_id: str
    fingerprint: Sha256Hex
    epoch: str
    typology: Typology
    score_band: ScoreBand
    source_bank: BankId
    received_at: UtcDatetime


class SignalLookupResult(Frozen):
    fingerprint: Sha256Hex
    signals: list[SignalView]


class DeviceGroup(Frozen):
    device: str = Field(pattern=r"^DEV_\d{4,6}$")
    accounts: list[AccountToken]  # other accounts of this bank using the same device


class DeviceLinksResult(Frozen):
    account: AccountToken
    groups: list[DeviceGroup]
    shared_account_count: int = Field(ge=0)  # distinct other accounts sharing any device


class InflowPatternResult(Frozen):
    """Inflow count and how many sit just under a reporting threshold (structuring)."""

    account: AccountToken
    window_hours: int = Field(gt=0)
    threshold_paise: Paise
    inflow_count: int = Field(ge=0)
    near_threshold_count: int = Field(ge=0)  # within 10% below the threshold
    total_inflow_paise: Paise
    distinct_senders: int = Field(ge=0)


ToolData = (
    Alert
    | AccountProfile
    | FanoutResult
    | DormantInflowResult
    | TraceResult
    | SimilarCasesResult
    | PlaybookResult
    | HoldCalculation
    | SignalLookupResult
    | DeviceLinksResult
    | InflowPatternResult
)

DATA_MODEL_FOR_TOOL: dict[ToolName, type[Frozen]] = {
    ToolName.GET_ALERT: Alert,
    ToolName.ACCOUNT_PROFILE: AccountProfile,
    ToolName.FANOUT_CHECK: FanoutResult,
    ToolName.DORMANT_INFLOW_CHECK: DormantInflowResult,
    ToolName.TRACE_FUNDS: TraceResult,
    ToolName.SIMILAR_CASES: SimilarCasesResult,
    ToolName.PLAYBOOK: PlaybookResult,
    ToolName.HOLD_CALCULATOR: HoldCalculation,
    ToolName.SIGNAL_LOOKUP: SignalLookupResult,
    ToolName.DEVICE_LINKS: DeviceLinksResult,
    ToolName.INFLOW_PATTERN: InflowPatternResult,
}


# ---------------------------------------------------------------- envelope


class ToolCall(Frozen):
    """What the planner asks for."""

    tool: ToolName
    args: dict[str, Any]


class ToolResult(Frozen):
    call_id: CallId
    tool: ToolName
    tool_version: str = Field(pattern=r"^\d+\.\d+\.\d+$")
    bank_scope: BankId
    as_of: UtcDatetime
    args: dict[str, Any]
    data: ToolData
    alert_ref: AlertId | None = None

    @model_validator(mode="before")
    @classmethod
    def _data_matches_tool(cls, values: Any) -> Any:
        """Parse ``data`` with the model for ``tool`` (no union guessing)."""
        if isinstance(values, dict) and "tool" in values and "data" in values:
            model = DATA_MODEL_FOR_TOOL[ToolName(values["tool"])]
            data = values["data"]
            if isinstance(data, dict):
                values = {**values, "data": model.model_validate(data)}
            elif not isinstance(data, model):
                raise ValueError(f"{values['tool']} must return {model.__name__}, got {type(data).__name__}")
        return values
