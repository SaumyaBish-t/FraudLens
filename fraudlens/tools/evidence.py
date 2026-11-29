"""D2 tools: device_links, inflow_pattern, similar_cases, playbook, hold_calculator, signal_lookup.

Plus ``extract_features``: the code-computed feature vector used by similar_cases and the
risk score (never by the model).
"""

from __future__ import annotations

from datetime import timedelta

from pydantic import Field

from fraudlens.contracts.common import BankId, ScoreBand, Typology
from fraudlens.contracts.tools import (
    DeviceGroup,
    DeviceLinksResult,
    HoldCalculation,
    InflowPatternResult,
    PlaybookResult,
    SignalLookupResult,
    SignalView,
    SimilarCase,
    SimilarCasesResult,
    ToolName,
)
from fraudlens.retrieval import playbooks
from fraudlens.scoring.features import RawFeatures, similarity, vector
from fraudlens.scoring.taint import simulate
from fraudlens.tools.base import Args, ToolContext, ToolError, tool
from fraudlens.tools.core import (
    REVIEW_WINDOW,
    AccountArgs,
    DormantArgs,
    FanoutArgs,
    TraceArgs,
    _root_txn,
    account_profile,
    dormant_inflow_check,
    fanout_check,
    trace_funds,
)
from fraudlens.tools.store import parse_ts

STRUCTURING_THRESHOLD_PAISE = 50_000 * 100
ACCT = Field(pattern=r"^ACC_\d{4,6}$")

# ---------------------------------------------------------------- device_links


@tool(ToolName.DEVICE_LINKS, AccountArgs, "Other accounts of this bank that use the same device(s) as this account.")
def device_links(ctx: ToolContext, a: AccountArgs) -> DeviceLinksResult:
    acc = ctx.view.account(a.account)
    store = ctx.view.store
    groups, others = [], set()
    for d in acc.devices:
        peers = sorted(x for x in store.device_index.get(d, []) if x != a.account and ctx.view.owns(x))
        if peers:
            groups.append(DeviceGroup(device=d, accounts=peers))
            others.update(peers)
    return DeviceLinksResult(account=a.account, groups=groups, shared_account_count=len(others))


# ---------------------------------------------------------------- inflow_pattern


class InflowArgs(Args):
    account: str = ACCT
    window_hours: int = Field(default=24, ge=1, le=168)


@tool(ToolName.INFLOW_PATTERN, InflowArgs,
      "Inflows in the last window_hours: count, distinct senders, and how many sit within 10% below ₹50,000.")
def inflow_pattern(ctx: ToolContext, a: InflowArgs) -> InflowPatternResult:
    ctx.view.account(a.account)
    ins = [t for t in ctx.view.txns_of(a.account, ctx.as_of - timedelta(hours=a.window_hours), ctx.as_of)
           if t.to_account == a.account]
    lo = int(STRUCTURING_THRESHOLD_PAISE * 0.9)
    near = sum(1 for t in ins if lo <= t.amount_paise < STRUCTURING_THRESHOLD_PAISE)
    return InflowPatternResult(account=a.account, window_hours=a.window_hours, threshold_paise=STRUCTURING_THRESHOLD_PAISE,
                               inflow_count=len(ins), near_threshold_count=near,
                               total_inflow_paise=sum(t.amount_paise for t in ins),
                               distinct_senders=len({t.from_account for t in ins}))


# ---------------------------------------------------------------- features + similar_cases


def extract_features(ctx: ToolContext, account: str) -> RawFeatures:
    """Deterministic features for one account at ctx.as_of (same space as the past-case corpus)."""
    prof = account_profile(ctx, AccountArgs(account=account))
    fan = fanout_check(ctx, FanoutArgs(account=account, window_min=30))
    dor = dormant_inflow_check(ctx, DormantArgs(account=account))
    dev = device_links(ctx, AccountArgs(account=account))
    inf = inflow_pattern(ctx, InflowArgs(account=account))
    try:
        tr = trace_funds(ctx, TraceArgs(account=account, depth=2, window_min=60))
        share = tr.total_traced_paise / tr.root_tainted_paise if tr.root_tainted_paise else 0.0
    except ToolError:
        share = 0.0
    kind = ctx.view.store.accounts[account].kind
    return RawFeatures(
        fanout_recipients=fan.distinct_recipients,
        inflow_ratio=dor.ratio_to_baseline,
        # never used since opening: count dormancy from the opening date, not as "very dormant"
        days_dormant=dor.days_since_prior_activity if dor.days_since_prior_activity is not None else prof.age_days,
        account_age_days=prof.age_days,
        shared_accounts=dev.shared_account_count,
        near_threshold=inf.near_threshold_count,
        traced_share=round(share, 4),
        is_business=int(kind in ("business", "current", "merchant")),
    )


class SimilarArgs(Args):
    account: str = ACCT
    k: int = Field(default=3, ge=1, le=10)


@tool(ToolName.SIMILAR_CASES, SimilarArgs,
      "Top-k past cases most similar to this account's current pattern (features computed by code).")
def similar_cases(ctx: ToolContext, a: SimilarArgs) -> SimilarCasesResult:
    ctx.view.account(a.account)
    q = vector(extract_features(ctx, a.account))
    corpus = [c for c in ctx.view.store.cases if not c.get("holdout")]
    if not corpus:
        raise ToolError("no past cases loaded")
    scored = sorted(corpus, key=lambda c: (-similarity(q, c["vector"]), c["case_id"]))[: a.k]
    return SimilarCasesResult(k=a.k, cases=[
        SimilarCase(case_id=c["case_id"], similarity=round(similarity(q, c["vector"]), 4),
                    typologies=[Typology(t) for t in c["typologies"]], outcome=c["outcome"], summary=c["summary"])
        for c in scored
    ])


# ---------------------------------------------------------------- playbook


class PlaybookArgs(Args):
    typology: Typology


@tool(ToolName.PLAYBOOK, PlaybookArgs, "Playbook rules (stable IDs and thresholds) for one typology.")
def playbook(ctx: ToolContext, a: PlaybookArgs) -> PlaybookResult:
    return PlaybookResult(typology=a.typology, rules=playbooks.load().get(a.typology, []))


# ---------------------------------------------------------------- hold_calculator


class HoldArgs(Args):
    account: str = ACCT
    from_txn_id: str | None = Field(default=None, pattern=r"^TX-\d{7}$")


@tool(ToolName.HOLD_CALCULATOR, HoldArgs,
      "Proportional hold for one account of this bank: traced tainted amount still in it (pro-rata), "
      "current balance, hold = min(traced, balance), innocent balance left usable.")
def hold_calculator(ctx: ToolContext, a: HoldArgs) -> HoldCalculation:
    acc = ctx.view.account(a.account)
    root = _root_txn(ctx, TraceArgs(account=a.account, from_txn_id=a.from_txn_id))
    if root.to_account != a.account:
        raise ToolError("hold_calculator needs an inflow into the account (from_txn_id must credit it)")
    res = simulate(ctx.view, a.account, root, ctx.as_of, max_depth=1)
    traced = res.residual.get(a.account, 0)
    balance = max(0, ctx.view.store.balance_at(a.account, ctx.as_of))
    hold = min(traced, balance)
    return HoldCalculation(account=a.account, bank_id=BankId(acc.bank_id), traced_paise=traced, balance_paise=balance,
                           hold_amount_paise=hold, innocent_balance_paise=balance - hold)


# ---------------------------------------------------------------- signal_lookup


@tool(ToolName.SIGNAL_LOOKUP, AccountArgs,
      "Cross-bank signals other banks shared about this account (privacy-preserving fingerprint match on the ledger).")
def signal_lookup(ctx: ToolContext, a: AccountArgs) -> SignalLookupResult:
    from fraudlens.ledger_client import LedgerRejected, LedgerUnavailable, account_fingerprint

    ctx.view.account(a.account)
    if ctx.ledger is None:
        raise ToolError("ledger not configured")
    fp = account_fingerprint(ctx.view.store, a.account)
    try:
        r = ctx.ledger.lookup_signal(BankId(ctx.view.bank_id), f"system:{ctx.view.bank_id}MSP", fp)
    except (LedgerUnavailable, LedgerRejected) as e:
        raise ToolError(str(e)) from e
    views = [SignalView(signal_id=s["signal_id"], fingerprint=s["fingerprint"], epoch=s["epoch"],
                        typology=Typology(s["typology"]), score_band=ScoreBand(s["score_band"]),
                        source_bank=BankId(s["source_msp"].removesuffix("MSP")), received_at=parse_ts(s["ts"]))
             for s in r["signals"]]
    return SignalLookupResult(fingerprint=fp, signals=views)


__all__ = ["extract_features", "REVIEW_WINDOW"]
