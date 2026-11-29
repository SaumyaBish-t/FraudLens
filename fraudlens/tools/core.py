"""D1 tools: get_alert, account_profile, fanout_check, dormant_inflow_check, trace_funds.

All read-only and bank-scoped. ``as_of`` caps what a tool can see.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from pydantic import Field

from fraudlens.contracts.common import BankId, Channel
from fraudlens.contracts.tools import (
    AccountProfile,
    Alert,
    DormantInflowResult,
    FanoutResult,
    Hop,
    ToolName,
    TracePath,
    TraceResult,
    TruncatedReason,
    Transfer,
    UntrustedText,
)
from fraudlens.scoring.taint import TaintHop, TaintResult, simulate
from fraudlens.tools.base import Args, ToolContext, ToolError, tool
from fraudlens.tools.store import TxnRow, parse_ts

DORMANT_DAYS = 30  # no activity for this long before the review window => dormant
REVIEW_WINDOW = timedelta(hours=24)
MAX_PATHS = 200


def _end(ctx: ToolContext, end_ts: datetime | None) -> datetime:
    return min(end_ts, ctx.as_of) if end_ts else ctx.as_of


def _transfer(t: TxnRow) -> Transfer:
    return Transfer(
        txn_id=t.txn_id, from_account=t.from_account, to_account=t.to_account, to_bank_id=BankId(t.to_bank),
        amount_paise=t.amount_paise, ts=t.ts, channel=Channel(t.channel),
        remark=UntrustedText(untrusted_text=t.remark[:500]) if t.remark else None,
    )


# ---------------------------------------------------------------- get_alert


class AlertArgs(Args):
    alert_id: str = Field(pattern=r"^ALERT-\d{4,6}$")


@tool(ToolName.GET_ALERT, AlertArgs, "Alert fields and the rule that fired.")
def get_alert(ctx: ToolContext, a: AlertArgs) -> Alert:
    raw = ctx.view.alert(a.alert_id)
    return Alert(
        alert_id=raw["alert_id"], bank_id=BankId(raw["bank_id"]), account=raw["account"], rule_id=raw["rule_id"],
        rule_name=raw["rule_name"], triggered_at=parse_ts(raw["triggered_at"]),
        trigger_txn_ids=raw["trigger_txn_ids"], auto_signal_received=bool(raw.get("auto_signal_received", False)),
    )


# ---------------------------------------------------------------- account_profile


class AccountArgs(Args):
    account: str = Field(pattern=r"^ACC_\d{4,6}$")


@tool(ToolName.ACCOUNT_PROFILE, AccountArgs,
      "Account age, usual monthly volume and txn count (90 days before the 24h review window), last activity before "
      "the review window, dormancy and current balance.")
def account_profile(ctx: ToolContext, a: AccountArgs) -> AccountProfile:
    acc = ctx.view.account(a.account)
    end = ctx.as_of
    window_start = end - REVIEW_WINDOW
    # "usual" volume = the 90 days before the 24h review window, so today's activity does not hide the anomaly
    t90 = [t for t in ctx.view.txns_of(a.account, window_start - timedelta(days=90), window_start) if t.ts < window_start]
    inflow = sum(t.amount_paise for t in t90 if t.to_account == a.account)
    outflow = sum(t.amount_paise for t in t90 if t.from_account == a.account)
    prior = [t for t in ctx.view.txns_of(a.account, None, window_start) if t.ts < window_start]
    last = prior[-1].ts if prior else None
    dormant = last is None or (window_start - last) >= timedelta(days=DORMANT_DAYS)
    store = ctx.view.store
    return AccountProfile(
        account=a.account, bank_id=BankId(acc.bank_id), opened_on=acc.opened_on,
        age_days=max(0, (end.date() - acc.opened_on).days),
        avg_monthly_inflow_paise=inflow // 3, avg_monthly_outflow_paise=outflow // 3, txn_count_90d=len(t90),
        last_activity_at=last, dormant=dormant, current_balance_paise=max(0, store.balance_at(a.account, end)),
    )


# ---------------------------------------------------------------- fanout_check


class FanoutArgs(Args):
    account: str = Field(pattern=r"^ACC_\d{4,6}$")
    window_min: int = Field(default=30, ge=1, le=1440)
    end_ts: datetime | None = None


@tool(ToolName.FANOUT_CHECK, FanoutArgs,
      "Outgoing transfers in [end_ts - window_min, end_ts]: distinct recipients, total, velocity per minute.")
def fanout_check(ctx: ToolContext, a: FanoutArgs) -> FanoutResult:
    ctx.view.account(a.account)
    end = _end(ctx, a.end_ts)
    outs = [t for t in ctx.view.txns_of(a.account, end - timedelta(minutes=a.window_min), end) if t.from_account == a.account]
    first, last = (outs[0].ts, outs[-1].ts) if outs else (None, None)
    span_min = max(1.0, (last - first).total_seconds() / 60) if outs else 1.0
    return FanoutResult(
        account=a.account, window_min=a.window_min, distinct_recipients=len({t.to_account for t in outs}),
        total_out_paise=sum(t.amount_paise for t in outs), velocity_per_min=round(len(outs) / span_min, 4),
        first_ts=first, last_ts=last, transfers=[_transfer(t) for t in outs],
    )


# ---------------------------------------------------------------- dormant_inflow_check


class DormantArgs(Args):
    account: str = Field(pattern=r"^ACC_\d{4,6}$")
    window_hours: int = Field(default=24, ge=1, le=168)
    end_ts: datetime | None = None


@tool(ToolName.DORMANT_INFLOW_CHECK, DormantArgs,
      "Inflow in the last window_hours compared with the account's own 90-day daily average, and days since prior activity.")
def dormant_inflow_check(ctx: ToolContext, a: DormantArgs) -> DormantInflowResult:
    ctx.view.account(a.account)
    end = _end(ctx, a.end_ts)
    start = end - timedelta(hours=a.window_hours)
    window = ctx.view.txns_of(a.account, start, end)
    inflow = sum(t.amount_paise for t in window if t.to_account == a.account)
    base = [t for t in ctx.view.txns_of(a.account, start - timedelta(days=90), start) if t.ts < start]
    baseline = sum(t.amount_paise for t in base if t.to_account == a.account) // 90
    prior = base[-1].ts if base else None
    if prior is None:
        older = [t for t in ctx.view.txns_of(a.account, None, start) if t.ts < start]
        prior = older[-1].ts if older else None
    return DormantInflowResult(
        account=a.account, window_hours=a.window_hours, inflow_paise=inflow, baseline_daily_avg_paise=baseline,
        ratio_to_baseline=round(inflow / max(baseline, 100), 2),
        days_since_prior_activity=(start - prior).days if prior else None,
    )


# ---------------------------------------------------------------- trace_funds


class TraceArgs(Args):
    account: str = Field(pattern=r"^ACC_\d{4,6}$")
    depth: int = Field(default=3, ge=1, le=6)
    window_min: int = Field(default=60, ge=1, le=1440)
    from_txn_id: str | None = Field(default=None, pattern=r"^TX-\d{7}$")


def _root_txn(ctx: ToolContext, a: TraceArgs) -> TxnRow:
    if a.from_txn_id:
        t = ctx.view.txn(a.from_txn_id)
        if a.account not in (t.from_account, t.to_account):
            raise ToolError(f"{a.from_txn_id} does not involve {a.account}")
        if t.ts > ctx.as_of:
            raise ToolError(f"{a.from_txn_id} is after the investigation time")
        return t
    ins = [t for t in ctx.view.txns_of(a.account, ctx.as_of - REVIEW_WINDOW, ctx.as_of) if t.to_account == a.account]
    if not ins:
        raise ToolError(f"no inflow to {a.account} in the last 24h; pass from_txn_id")
    return max(ins, key=lambda t: (t.amount_paise, -t.seq))


def _paths(res: TaintResult, own_bank: str, is_sink) -> list[TracePath]:
    by_src: dict[str, list[TaintHop]] = {}
    for h in res.hops:
        by_src.setdefault(h.txn.from_account, []).append(h)
    root_share = max(1, res.root_tainted_paise)
    paths: list[TracePath] = []

    def hop_model(h: TaintHop) -> Hop:
        t = h.txn
        return Hop(txn_id=t.txn_id, from_account=t.from_account, to_account=t.to_account, to_bank_id=BankId(t.to_bank),
                   amount_paise=t.amount_paise, tainted_amount_paise=h.tainted_paise,
                   share=round(min(1.0, h.tainted_paise / root_share), 6), ts=t.ts)

    def leaf(chain: list[TaintHop]) -> None:
        last = chain[-1].txn
        to = last.to_account
        if last.to_bank != own_bank:
            reason, exits = TruncatedReason.BANK_BOUNDARY, BankId(last.to_bank)
        elif is_sink(to):
            reason, exits = TruncatedReason.NO_OUTFLOW, None
        elif to in res.depth_capped or (res.residual.get(to, 0) > 0 and res.depth_of.get(to, 0) >= res.max_depth):
            reason, exits = TruncatedReason.DEPTH, None
        elif res.residual.get(to, 0) > 0 and res.window_end is not None:
            reason, exits = TruncatedReason.WINDOW, None
        else:
            reason, exits = TruncatedReason.NO_OUTFLOW, None
        if len(paths) < MAX_PATHS:
            paths.append(TracePath(hops=[hop_model(h) for h in chain], terminal_account=to, exits_to_bank=exits,
                                   truncated_reason=reason))

    def walk(account: str, after_seq: int, chain: list[TaintHop]) -> None:
        nxt = [h for h in by_src.get(account, []) if h.txn.seq > after_seq and h not in chain]
        if not nxt:
            if chain:  # no tainted outflow from the root yet: no paths, all taint still in the root
                leaf(chain)
            return
        for h in nxt:
            if len(paths) >= MAX_PATHS:
                return
            if h.txn.to_bank != own_bank or is_sink(h.txn.to_account):
                leaf(chain + [h])
            else:
                walk(h.txn.to_account, h.txn.seq, chain + [h])

    if res.hops and res.hops[0].txn is res.root_txn and res.root_txn.from_account == res.root_account:
        first = res.hops[0]
        if first.txn.to_bank != own_bank or is_sink(first.txn.to_account):
            leaf([first])
        else:
            walk(first.txn.to_account, first.txn.seq, [first])
    else:
        walk(res.root_account, res.root_txn.seq, [])
    return paths


@tool(ToolName.TRACE_FUNDS, TraceArgs,
      "Follow money from a tainted transfer (default: the largest inflow in the last 24h) using pro-rata taint, "
      "up to depth hops within window_min. Paths stop at this bank's boundary.")
def trace_funds(ctx: ToolContext, a: TraceArgs) -> TraceResult:
    ctx.view.account(a.account)
    root = _root_txn(ctx, a)
    window_end = root.ts + timedelta(minutes=a.window_min)
    end = min(ctx.as_of, window_end)
    res = simulate(ctx.view, a.account, root, end, a.depth)
    res.window_end = window_end if window_end < ctx.as_of else None
    store = ctx.view.store
    paths = _paths(res, ctx.view.bank_id, lambda acct: store.accounts[acct].role == "cash_sink")
    if root.to_account == a.account:
        traced = res.root_tainted_paise - res.residual.get(a.account, 0)
    else:
        traced = res.root_tainted_paise
    return TraceResult(
        root_account=a.account, root_txn_id=root.txn_id, root_ts=root.ts, depth=a.depth, window_min=a.window_min, root_tainted_paise=res.root_tainted_paise,
        total_traced_paise=traced, paths=paths,
    )
