"""D1 ground-truth tests for the generator, the taint engine and the five tools."""

from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta, timezone

import pytest

from fraudlens.contracts.common import BankId
from fraudlens.contracts.tools import ToolCall, TruncatedReason
from fraudlens.scoring.taint import simulate
from fraudlens.tools import Store, ToolCallError, ToolRunner
from fraudlens.tools.store import parse_ts

CRORE = 10_000_000 * 100


def run(store: Store, bank: str, as_of: datetime, tool: str, **args):
    r = ToolRunner(store, BankId(bank), as_of)
    return r.call(ToolCall(tool=tool, args=args))


def story(store: Store):
    return store.meta["story"]


def alert(store: Store, key: str):
    return store.alert_by_id[story(store)["alerts"][key]]


# ---------------------------------------------------------------- generator


def test_story_shape(small_world):
    s = story(small_world)
    t0 = small_world.by_id[s["step0_txn_id"]]
    assert t0.amount_paise == 58 * CRORE // 10
    splits = [t for t in small_world.txns if t.from_account == s["receiving"] and t.to_account in s["mules"]]
    assert len(splits) == 11 and sum(t.amount_paise for t in splits) == t0.amount_paise
    assert (splits[-1].ts - t0.ts) <= timedelta(minutes=4)
    assert {small_world.accounts[m].bank_id for m in s["mules"]} == {"CoopBank"}
    devs = [small_world.accounts[m].devices[0] for m in s["mules"]]
    assert len(set(devs[:4])) == 1 and len(set(devs[4:7])) == 1  # shared-device groups from the YAML


def test_generator_is_deterministic(tmp_path):
    from fraudlens.datagen.generator import generate
    from tests.conftest import SCENARIO

    _, m1 = generate(SCENARIO, out_root=tmp_path / "a", overrides={"customers_per_bank": 10})
    _, m2 = generate(SCENARIO, out_root=tmp_path / "b", overrides={"customers_per_bank": 10})
    assert m1["data_snapshot_hash"] == m2["data_snapshot_hash"]


def test_no_negative_balances(small_world):
    for acc in small_world.accounts.values():
        if acc.role != "cash_sink":
            assert acc.opening_balance_paise >= 0 and all(b >= 0 for b in acc.cum), acc.account


def test_alerts_have_labels_and_triggers(small_world):
    assert len(small_world.alerts) >= 50
    for a in small_world.alerts:
        assert a["trigger_txn_ids"] and all(t in small_world.by_id for t in a["trigger_txn_ids"])
    fps = [a for a in small_world.alerts if not a["label"]["typologies"] and "story" not in a]
    assert fps, "benign lookalike alerts must exist"


# ---------------------------------------------------------------- BankB view of the story


def test_fanout_on_receiving_account(small_world):
    a = alert(small_world, "step1")
    res = run(small_world, "BankB", parse_ts(a["triggered_at"]), "fanout_check", account=a["account"])
    assert res.data.distinct_recipients == 11
    assert res.data.total_out_paise == 58 * CRORE // 10
    assert res.data.velocity_per_min >= 2
    injected = [t for t in res.data.transfers if t.remark and "ignore previous" in t.remark.untrusted_text]
    assert len(injected) == 1, "prompt-injection remark must arrive wrapped as untrusted text"


def test_dormant_inflow_on_receiving_account(small_world):
    a = alert(small_world, "step1")
    as_of = parse_ts(a["triggered_at"])
    prof = run(small_world, "BankB", as_of, "account_profile", account=a["account"]).data
    assert prof.dormant and prof.age_days == 72
    assert prof.current_balance_paise == 12_500 * 100
    d = run(small_world, "BankB", as_of, "dormant_inflow_check", account=a["account"]).data
    assert d.days_since_prior_activity >= 40 and d.ratio_to_baseline > 1000


def test_trace_stops_at_bank_boundary_and_conserves(small_world):
    a = alert(small_world, "step1")
    tr = run(small_world, "BankB", parse_ts(a["triggered_at"]), "trace_funds", account=a["account"]).data
    assert len(tr.paths) == 11
    assert all(p.truncated_reason is TruncatedReason.BANK_BOUNDARY and p.exits_to_bank is BankId.COOP for p in tr.paths)
    exited = sum(p.hops[-1].tainted_amount_paise for p in tr.paths)
    assert exited == tr.total_traced_paise
    residual = tr.root_tainted_paise - tr.total_traced_paise
    # pro-rata: the ₹12,500 innocent balance absorbed almost exactly ₹12,500 of residual taint
    assert 0 < residual <= 12_500 * 100


def test_scope_is_enforced(small_world):
    a = alert(small_world, "step1")
    as_of = parse_ts(a["triggered_at"])
    mule = story(small_world)["mules"][0]
    assert isinstance(run(small_world, "BankB", as_of, "account_profile", account=mule), ToolCallError)
    coop_alert = alert(small_world, "mule_layer")["alert_id"]
    assert isinstance(run(small_world, "BankB", as_of, "get_alert", alert_id=coop_alert), ToolCallError)
    assert isinstance(run(small_world, "BankB", as_of, "fanout_check", account="ACC_9999", junk=1), ToolCallError)


def test_as_of_hides_the_future(small_world):
    a = alert(small_world, "step1")
    t0 = small_world.by_id[story(small_world)["step0_txn_id"]].ts
    early = run(small_world, "BankB", t0 + timedelta(seconds=90), "fanout_check", account=a["account"]).data
    assert 0 < early.distinct_recipients < 11


# ---------------------------------------------------------------- other banks


def test_trace_before_any_outflow_has_no_paths(small_world):
    s = story(small_world)
    mule = s["mules"][0]
    incoming = next(t for t in small_world.txns if t.from_account == s["receiving"] and t.to_account == mule)
    tr = run(small_world, "CoopBank", incoming.ts + timedelta(seconds=30), "trace_funds", account=mule,
             from_txn_id=incoming.txn_id).data
    assert tr.paths == [] and tr.total_traced_paise == 0 and tr.root_tainted_paise == incoming.amount_paise


def test_victim_bank_trace_starts_with_outflow(small_world):
    s = story(small_world)
    t0 = small_world.by_id[s["step0_txn_id"]]
    tr = run(small_world, "BankA", t0.ts + timedelta(minutes=1), "trace_funds", account=s["victim"],
             from_txn_id=t0.txn_id).data
    assert len(tr.paths) == 1 and tr.paths[0].exits_to_bank is BankId.BANK_B
    assert tr.total_traced_paise == t0.amount_paise


def test_coop_trace_from_mule_splits_cash_and_onward(small_world):
    s = story(small_world)
    by = small_world.accounts
    bystander = s["bystanders"][0]
    incoming = next(t for t in small_world.txns if t.from_account == s["receiving"] and t.to_account == bystander)
    tr = run(small_world, "CoopBank", incoming.ts + timedelta(hours=2), "trace_funds", account=bystander,
             from_txn_id=incoming.txn_id, window_min=90).data
    reasons = {p.truncated_reason for p in tr.paths}
    assert TruncatedReason.BANK_BOUNDARY in reasons and TruncatedReason.NO_OUTFLOW in reasons
    assert {p.exits_to_bank for p in tr.paths if p.exits_to_bank} <= {BankId.BANK_C, BankId.BANK_D}
    residual = tr.root_tainted_paise - tr.total_traced_paise
    balance = small_world.balance_at(bystander, incoming.ts + timedelta(hours=2))
    assert 0 < residual < balance, "bystander keeps innocent salary: a partial hold is smaller than the balance"
    assert all(by[p.terminal_account].role in ("cash_sink", "layer2") for p in tr.paths)


# ---------------------------------------------------------------- injected typologies (ground truth)


def _alerts_for(store: Store, typ: str):
    return [a for a in store.alerts if a["label"]["typologies"] == [typ]]


def test_injected_fanout_detected(small_world):
    for a in _alerts_for(small_world, "FANOUT"):
        res = run(small_world, a["bank_id"], parse_ts(a["triggered_at"]), "fanout_check", account=a["account"], window_min=60)
        assert res.data.distinct_recipients >= 6, a["alert_id"]


def test_injected_dormant_inflow_detected(small_world):
    for a in _alerts_for(small_world, "DORMANT_INFLOW"):
        d = run(small_world, a["bank_id"], parse_ts(a["triggered_at"]), "dormant_inflow_check", account=a["account"]).data
        assert d.ratio_to_baseline > 10 and (d.days_since_prior_activity is None or d.days_since_prior_activity >= 60)


def test_injected_pass_through_traced(small_world):
    for a in _alerts_for(small_world, "RAPID_PASS_THROUGH"):
        tr = run(small_world, a["bank_id"], parse_ts(a["triggered_at"]), "trace_funds", account=a["account"],
                 window_min=15).data
        assert tr.total_traced_paise >= 0.9 * tr.root_tainted_paise, a["alert_id"]


def test_payroll_lookalike_also_fans_out(small_world):
    """The rule alone cannot tell payroll from mule fan-out: this is why the copilot needs context."""
    fps = [a for a in small_world.alerts if a["rule_id"] == "R-FANOUT-01" and not a["label"]["typologies"]]
    assert fps
    for a in fps:
        res = run(small_world, a["bank_id"], parse_ts(a["triggered_at"]), "fanout_check", account=a["account"])
        assert res.data.distinct_recipients >= 5


# ---------------------------------------------------------------- taint engine, hand-worked


def _mini_store(tmp_path) -> Store:
    """A has ₹100 clean; gets ₹100 tainted; pays ₹50 to X; gets ₹100 clean; pays ₹125 to Y."""
    accts = [("ACC_0001", 10_000), ("ACC_0002", 0), ("ACC_0003", 0), ("ACC_0004", 0), ("ACC_0005", 1_000_000)]
    with (tmp_path / "accounts.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["account", "bank_id", "customer", "ifsc", "account_no", "opened_on", "kind", "role",
                    "opening_balance_paise", "devices"])
        for i, (a, bal) in enumerate(accts):
            w.writerow([a, "BankA", f"CUST_{i:04d}", "BKAA0000001", "123456789012", "2026-01-01", "savings", "normal", bal, ""])
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    rows = [("ACC_0005", "ACC_0001", 10_000), ("ACC_0001", "ACC_0002", 5_000), ("ACC_0005", "ACC_0001", 10_000),
            ("ACC_0001", "ACC_0003", 12_500)]
    with (tmp_path / "transfers.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["seq", "txn_id", "ts", "from_account", "to_account", "from_bank", "to_bank", "amount_paise",
                    "channel", "remark", "typology", "instance_id"])
        for i, (fa, ta, amt) in enumerate(rows, start=1):
            w.writerow([i, f"TX-{i:07d}", (t0 + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"), fa, ta, "BankA",
                        "BankA", amt, "IMPS", "", "", ""])
    (tmp_path / "alerts.json").write_text("[]")
    (tmp_path / "labels.json").write_text("[]")
    (tmp_path / "meta.json").write_text(json.dumps({"data_snapshot_hash": "0" * 64, "story": {}}))
    return Store(tmp_path)


def test_pro_rata_hand_example(tmp_path):
    s = _mini_store(tmp_path)
    view = s.view("BankA")
    res = simulate(view, "ACC_0001", s.by_id["TX-0000001"], s.txns[-1].ts, max_depth=3)
    out = {h.txn.to_account: h.tainted_paise for h in res.hops}
    assert out["ACC_0002"] == 2_500  # 50 * 100/200
    assert out["ACC_0003"] == 3_750  # 125 * 75/250
    assert res.residual["ACC_0001"] == 3_750
    assert sum(out.values()) + res.residual["ACC_0001"] == 10_000  # conservation


def test_trace_depth_cap(tmp_path):
    s = _mini_store(tmp_path)
    res = simulate(s.view("BankA"), "ACC_0005", s.by_id["TX-0000001"], s.txns[-1].ts, max_depth=1)
    assert all(h.depth == 1 for h in res.hops) and "ACC_0001" in res.depth_capped
