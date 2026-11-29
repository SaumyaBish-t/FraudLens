"""Typology entailment: does a tool output meet the playbook thresholds for a typology?

Used twice:
  - the risk score asks which typologies fire on ALL tool outputs of a run;
  - the verifier asks whether a typology claim is supported by the outputs it CITES.
"""

from __future__ import annotations

from datetime import timedelta

from fraudlens.contracts.common import Typology
from fraudlens.contracts.tools import ToolName, ToolResult
from fraudlens.retrieval.playbooks import primary_thresholds


def _fanout(r: ToolResult, th) -> tuple[bool, str]:
    d = r.data
    ok = d.distinct_recipients >= th.get("min_distinct_recipients", 5) and d.window_min <= th.get("max_window_min", 60)
    return ok, f"{d.distinct_recipients} recipients in {d.window_min} min"


def _dormant(r: ToolResult, th) -> tuple[bool, str]:
    d = r.data
    days_ok = d.days_since_prior_activity is None or d.days_since_prior_activity >= th.get("min_days_since_prior_activity", 30)
    ok = days_ok and d.ratio_to_baseline >= th.get("min_ratio_to_baseline", 20)
    days = "no prior activity" if d.days_since_prior_activity is None else f"{d.days_since_prior_activity} days quiet"
    return ok, f"{days}, {d.ratio_to_baseline:,.0f}x baseline"


def _pass_through(r: ToolResult, th) -> tuple[bool, str]:
    d = r.data
    if not d.root_tainted_paise:
        return False, "nothing traced"
    limit = timedelta(minutes=th.get("max_first_hop_min", 15))
    first = {p.hops[0].txn_id: p.hops[0] for p in d.paths if p.hops and p.hops[0].from_account == d.root_account}
    fast = sum(h.tainted_amount_paise for h in first.values() if h.ts - d.root_ts <= limit)
    share = fast / d.root_tainted_paise
    return share >= th.get("min_traced_share", 0.8), f"{share:.0%} left within {limit.seconds // 60} min"


def _circular(r: ToolResult, th) -> tuple[bool, str]:
    d = r.data
    loops = [p for p in d.paths if p.terminal_account == d.root_account and len(p.hops) >= th.get("min_cycle_len", 3)]
    return bool(loops), f"{len(loops)} path(s) return to origin"


def _structuring(r: ToolResult, th) -> tuple[bool, str]:
    d = r.data
    return d.near_threshold_count >= th.get("min_near_threshold_count", 5), f"{d.near_threshold_count} near-threshold inflows"


def _shared_device(r: ToolResult, th) -> tuple[bool, str]:
    d = r.data
    return d.shared_account_count >= th.get("min_shared_accounts", 2), f"{d.shared_account_count} accounts share a device"


RULES = {
    Typology.FANOUT: (ToolName.FANOUT_CHECK, _fanout),
    Typology.DORMANT_INFLOW: (ToolName.DORMANT_INFLOW_CHECK, _dormant),
    Typology.RAPID_PASS_THROUGH: (ToolName.TRACE_FUNDS, _pass_through),
    Typology.CIRCULAR_FLOW: (ToolName.TRACE_FUNDS, _circular),
    Typology.STRUCTURING: (ToolName.INFLOW_PATTERN, _structuring),
    Typology.MULE_RING_SHARED_DEVICE: (ToolName.DEVICE_LINKS, _shared_device),
}


def check(typology: Typology, results: list[ToolResult]) -> tuple[bool, str, str | None]:
    """(entailed, explanation, call_id that entails it)."""
    tool, fn = RULES[typology]
    th = primary_thresholds(typology)
    reasons = []
    for r in results:
        if r.tool is tool:
            ok, why = fn(r, th)
            if ok:
                return True, why, r.call_id
            reasons.append(f"{r.call_id}: {why}")
    if not reasons:
        return False, f"no cited {tool.value} output", None
    return False, "; ".join(reasons) + " (below playbook threshold)", None


def fired(results: list[ToolResult]) -> dict[Typology, tuple[str, str]]:
    """Typologies entailed by any result: {typology: (explanation, call_id)}."""
    out = {}
    for t in RULES:
        ok, why, cid = check(t, results)
        if ok:
            out[t] = (why, cid)
    return out
