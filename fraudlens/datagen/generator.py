"""Synthetic, bank-partitioned transaction world with labelled typologies.

Output (``data/<scenario_id>/``):
    accounts.csv   account, bank_id, customer, ifsc, account_no, opened_on, kind, role,
                   opening_balance_paise, devices (";"-joined)
    transfers.csv  seq, txn_id, ts, from_account, to_account, from_bank, to_bank,
                   amount_paise, channel, remark, typology, instance_id
    alerts.json    list of Alert (contract) dicts + "label": {"typologies": [...], "instance_id"}
    labels.json    typology instances: {instance_id, typology, accounts, txn_ids, alert_id}
    meta.json      scenario id, seed, story account map, data_snapshot_hash, counts
    fraudlens.duckdb  same tables for ad-hoc SQL

Everything is deterministic for a given scenario file + seed. All data is synthetic.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from fraudlens.contracts.common import BankId, Typology

RUPEE = 100
LAKH = 100_000 * RUPEE
CRORE = 100 * LAKH

BANKS = [b.value for b in BankId]

RULE_FOR_TYPOLOGY = {
    Typology.FANOUT: ("R-FANOUT-01", "High-value inflow followed by rapid fan-out"),
    Typology.DORMANT_INFLOW: ("R-DORMANT_INFLOW-01", "Large inflow into dormant account"),
    Typology.RAPID_PASS_THROUGH: ("R-PASS_THROUGH-01", "Funds passed through within minutes"),
    Typology.CIRCULAR_FLOW: ("R-CIRCULAR-01", "Circular flow returning to origin"),
    Typology.STRUCTURING: ("R-STRUCTURING-01", "Repeated deposits just under reporting threshold"),
    Typology.MULE_RING_SHARED_DEVICE: ("R-SHARED_DEVICE-01", "Accounts sharing a device moving funds to one collector"),
}
RULE_NAMES = {r: n for r, n in RULE_FOR_TYPOLOGY.values()} | {
    "R-LARGE_OUTFLOW-01": "Unusually large outflow from long-standing customer",
}


def _iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _parse_offset(s: str) -> tuple[float, float]:
    """'+20s..+240s' -> (20, 240); '+0s' -> (0, 0)."""
    parts = [p.strip().lstrip("+").rstrip("s") for p in s.split("..")]
    lo = float(parts[0])
    return lo, float(parts[-1])


@dataclass
class Account:
    account: str
    bank_id: str
    customer: str
    ifsc: str
    account_no: str
    opened_on: date
    kind: str  # savings | current | business | merchant | cash_sink
    role: str  # normal | employer | merchant | victim | receiving | mule | layer2 | typology | lookalike | cash_sink
    opening_balance_paise: int
    devices: list[str] = field(default_factory=list)


@dataclass
class Txn:
    ts: datetime
    from_account: str
    to_account: str
    amount_paise: int
    channel: str
    remark: str | None = None
    typology: str | None = None
    instance_id: str | None = None
    order: int = 0  # tie-breaker within identical timestamps
    txn_id: str = ""


@dataclass
class World:
    scenario_id: str
    seed: int
    start: datetime
    accounts: dict[str, Account] = field(default_factory=dict)
    txns: list[Txn] = field(default_factory=list)
    alerts: list[dict[str, Any]] = field(default_factory=list)
    labels: list[dict[str, Any]] = field(default_factory=list)
    story: dict[str, Any] = field(default_factory=dict)
    cases: list[dict[str, Any]] = field(default_factory=list)


# Raw feature ranges per case template, uniform (lo, hi). Keys follow fraudlens.scoring.features.FEATURES.
CASE_TEMPLATES: dict[str, dict[str, tuple[float, float]]] = {
    "FANOUT": dict(fanout_recipients=(6, 14), inflow_ratio=(50, 5000), days_dormant=(0, 20), account_age_days=(60, 400),
                   shared_accounts=(0, 1), near_threshold=(0, 0), traced_share=(0.7, 1), is_business=(0, 0)),
    "DORMANT_INFLOW": dict(fanout_recipients=(0, 3), inflow_ratio=(100, 100000), days_dormant=(60, 300),
                           account_age_days=(300, 2000), shared_accounts=(0, 0), near_threshold=(0, 0),
                           traced_share=(0, 0.5), is_business=(0, 0)),
    "RAPID_PASS_THROUGH": dict(fanout_recipients=(1, 2), inflow_ratio=(20, 2000), days_dormant=(0, 30),
                               account_age_days=(30, 200), shared_accounts=(0, 1), near_threshold=(0, 0),
                               traced_share=(0.85, 1), is_business=(0, 0)),
    "CIRCULAR_FLOW": dict(fanout_recipients=(1, 1), inflow_ratio=(2, 20), days_dormant=(0, 10), account_age_days=(150, 900),
                          shared_accounts=(0, 0), near_threshold=(0, 0), traced_share=(0.9, 1), is_business=(0, 1)),
    "STRUCTURING": dict(fanout_recipients=(0, 1), inflow_ratio=(5, 50), days_dormant=(0, 10), account_age_days=(200, 900),
                        shared_accounts=(0, 0), near_threshold=(6, 14), traced_share=(0, 0.3), is_business=(0, 0)),
    "MULE_RING_SHARED_DEVICE": dict(fanout_recipients=(1, 2), inflow_ratio=(50, 5000), days_dormant=(0, 60),
                                    account_age_days=(10, 60), shared_accounts=(3, 6), near_threshold=(0, 0),
                                    traced_share=(0.8, 1), is_business=(0, 0)),
    "NONE_PAYROLL": dict(fanout_recipients=(10, 25), inflow_ratio=(1, 3), days_dormant=(0, 5), account_age_days=(1500, 3000),
                         shared_accounts=(0, 0), near_threshold=(0, 0), traced_share=(0, 0.3), is_business=(1, 1)),
    "NONE_FESTIVAL": dict(fanout_recipients=(0, 2), inflow_ratio=(3, 15), days_dormant=(0, 10), account_age_days=(300, 2000),
                          shared_accounts=(0, 0), near_threshold=(0, 0), traced_share=(0, 0.2), is_business=(0, 0)),
    "NONE_BUSINESS_CYCLE": dict(fanout_recipients=(1, 3), inflow_ratio=(1, 5), days_dormant=(0, 3),
                                account_age_days=(1000, 3000), shared_accounts=(0, 0), near_threshold=(0, 1),
                                traced_share=(0.3, 0.7), is_business=(1, 1)),
}

CASE_SUMMARIES = {
    "FANOUT": "Large inflow split to {r} new payees within minutes; recipients were fresh accounts.",
    "DORMANT_INFLOW": "Account quiet for {d} days suddenly received a very large credit.",
    "RAPID_PASS_THROUGH": "About {t}% of the inflow left within minutes to a single beneficiary.",
    "CIRCULAR_FLOW": "Funds returned to origin through intermediaries the same day.",
    "STRUCTURING": "{n} deposits just under the ₹50,000 threshold in one day from several senders.",
    "MULE_RING_SHARED_DEVICE": "{s} accounts on one device received and forwarded funds to a collector.",
    "NONE_PAYROLL": "Monthly payroll run by a long-standing employer account; matched HR records.",
    "NONE_FESTIVAL": "Festival-season gift from a family member; customer confirmed.",
    "NONE_BUSINESS_CYCLE": "Regular invoice and credit-note cycle between two trading firms.",
}

CASE_NOTES = {
    "confirmed_fraud": ["Hold placed on traced amount; LEA informed.", "Confirmed mule; account restricted after review.",
                        "Counterparty bank acknowledged hold within deadline."],
    "false_positive": ["Customer verified; alert closed.", "Benign pattern; rule threshold noted for tuning.",
                       "Documents provided; no further action."],
    "inconclusive": ["Insufficient cross-bank visibility; monitoring.", "Escalated for second review."],
}


class Generator:
    def __init__(self, scenario: dict[str, Any], seed: int | None = None, overrides: dict[str, Any] | None = None):
        self.sc = scenario
        self.seed = int(seed if seed is not None else scenario.get("seed", 42))
        self.rng = np.random.default_rng(self.seed)
        self.bg = {**scenario["background"], **(overrides or {})}
        self.start = _parse_iso(scenario["start"])
        self.hist_start = self.start - timedelta(days=int(self.bg["days_of_history"]))
        self.w = World(scenario_id=scenario["scenario_id"], seed=self.seed, start=self.start)
        self._acct_n = 1000
        self._cust_n = 1000
        self._dev_n = 1000
        self._order = 0
        self._instance_n = 0
        self.by_bank: dict[str, dict[str, list[str]]] = {b: {} for b in BANKS}
        self.cash_sink: dict[str, str] = {}

    # ------------------------------------------------------------ helpers

    def _new_account(self, bank: str, kind: str, role: str, opened_on: date, opening: int) -> Account:
        self._acct_n += 1
        self._cust_n += 1
        prefix = self.sc["banks"][bank]["ifsc_prefix"]
        branch = int(self.rng.integers(1, 999_999))
        acct_no = f"{int(self.rng.integers(10**11, 10**12 - 1))}"
        a = Account(
            account=f"ACC_{self._acct_n:04d}",
            bank_id=bank,
            customer=f"CUST_{self._cust_n:04d}",
            ifsc=f"{prefix}{branch:06d}",
            account_no=acct_no,
            opened_on=opened_on,
            kind=kind,
            role=role,
            opening_balance_paise=int(opening),
        )
        self.w.accounts[a.account] = a
        self.by_bank[bank].setdefault(role, []).append(a.account)
        return a

    def _new_device(self) -> str:
        self._dev_n += 1
        return f"DEV_{self._dev_n:04d}"

    def _txn(self, ts: datetime, frm: str, to: str, amount: int, channel: str, remark: str | None = None,
             typology: str | None = None, instance_id: str | None = None) -> Txn:
        self._order += 1
        t = Txn(ts=ts.replace(microsecond=0), from_account=frm, to_account=to, amount_paise=int(amount),
                channel=channel, remark=remark, typology=typology, instance_id=instance_id, order=self._order)
        self.w.txns.append(t)
        return t

    def _instance(self, typology: str) -> str:
        self._instance_n += 1
        return f"I-{self._instance_n:04d}"

    def _rand_ts(self, day_lo: float, day_hi: float) -> datetime:
        """Random timestamp between hist_start + day_lo and hist_start + day_hi (business-ish hours)."""
        day = int(self.rng.integers(int(day_lo), max(int(day_lo) + 1, int(day_hi))))
        sec = int(self.rng.integers(8 * 3600, 22 * 3600))
        return self.hist_start + timedelta(days=day, seconds=sec)

    def _amount(self, median_rupees: float, sigma: float = 0.8) -> int:
        return max(RUPEE, int(self.rng.lognormal(math.log(median_rupees), sigma)) * RUPEE)

    def _pick(self, items: list[str]) -> str:
        return items[int(self.rng.integers(0, len(items)))]

    def _alert(self, bank: str, account: str, rule_id: str, ts: datetime, trigger: list[Txn],
               typologies: list[str], instance_id: str | None) -> dict[str, Any]:
        a = {
            "bank_id": bank,
            "account": account,
            "rule_id": rule_id,
            "rule_name": RULE_NAMES[rule_id],
            "triggered_at": ts,
            "_trigger": trigger,
            "auto_signal_received": False,
            "label": {"typologies": typologies, "instance_id": instance_id},
        }
        self.w.alerts.append(a)
        return a

    # ------------------------------------------------------------ build

    def build(self) -> World:
        self._background()
        self._story()
        self._typologies()
        self._lookalikes()
        self._finalize()
        self._past_cases()
        return self.w

    def _background(self) -> None:
        n_cust = int(self.bg["customers_per_bank"])
        days = int(self.bg["days_of_history"])
        rate = float(self.bg["daily_txn_rate_per_account"])
        old = self.hist_start.date() - timedelta(days=400)
        for bank in BANKS:
            sink = self._new_account(bank, "cash_sink", "cash_sink", old, 0)
            self.cash_sink[bank] = sink.account
            n_emp = max(2, n_cust // 40)
            n_merch = max(3, n_cust // 20)
            for _ in range(n_emp):
                self._new_account(bank, "business", "employer", old, 5 * CRORE)
            for _ in range(n_merch):
                self._new_account(bank, "merchant", "merchant", old, 2 * LAKH)
            for _ in range(n_cust):
                opened = old + timedelta(days=int(self.rng.integers(0, 380)))
                a = self._new_account(bank, "savings", "normal", opened, self._amount(60_000, 0.7))
                a.devices = [self._new_device()]

        all_normals = [a for b in BANKS for a in self.by_bank[b]["normal"]]
        all_merchants = [a for b in BANKS for a in self.by_bank[b]["merchant"]]
        for acct_id in all_normals:
            acct = self.w.accounts[acct_id]
            bank = acct.bank_id
            employer = self._pick(self.by_bank[bank]["employer"])
            salary = self._amount(45_000, 0.5)
            dormant = self.rng.random() < 0.08  # some accounts go quiet for the last 60+ days
            active_until = days - 65 if dormant else days
            for month_start in range(0, days, 30):
                if month_start >= active_until:
                    break
                ts = self.hist_start + timedelta(days=month_start, hours=9, minutes=int(self.rng.integers(0, 50)))
                self._txn(ts, employer, acct_id, salary, "NEFT", remark="SALARY")
            n = int(self.rng.poisson(rate * active_until))
            for _ in range(n):
                ts = self._rand_ts(0, active_until)
                if self.rng.random() < 0.6:
                    to = self._pick(all_merchants)
                    self._txn(ts, acct_id, to, self._amount(600, 0.9), "UPI", remark="purchase")
                else:
                    to = self._pick(all_normals)
                    if to != acct_id:
                        self._txn(ts, acct_id, to, self._amount(900, 0.9), "UPI", remark="p2p")
        # merchants settle to employers' banks occasionally (keeps merchant balances bounded)
        for m in all_merchants:
            bank = self.w.accounts[m].bank_id
            for d in range(7, days, 7):
                ts = self.hist_start + timedelta(days=d, hours=23)
                self._txn(ts, m, self._pick(self.by_bank[bank]["employer"]), 0, "NEFT", remark="settlement")

    # ------------------------------------------------------------ the demo story

    def _story(self) -> None:
        st = self.sc["story"]
        start = self.start
        inst = self._instance("STORY")
        victim = self._new_account(st["victim"]["bank"], "savings", "victim",
                                   (start - timedelta(days=9000)).date(), int(st["victim"]["balance_rupees"]) * RUPEE)
        victim.devices = [self._new_device()]
        rc = st["receiving_account"]
        recv_bank = rc["bank"]
        recv = self._new_account(recv_bank, "savings", "receiving", (start - timedelta(days=int(rc["age_days"]))).date(), 0)
        recv.devices = [self._new_device()]
        prior = int(rc["prior_balance_rupees"]) * RUPEE
        # opening deposit + a few small debits, last activity exactly dormant_days_before ago
        opened_ts = datetime.combine(recv.opened_on, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=11)
        recv.opening_balance_paise = prior + 2_500 * RUPEE
        last = start - timedelta(days=int(rc["dormant_days_before"]))
        merchant = self._pick(self.by_bank[recv_bank]["merchant"])
        for i, frac in enumerate([0.3, 0.3, 0.4]):
            ts = opened_ts + (last - opened_ts) * ((i + 1) / 3)
            self._txn(ts, recv.account, merchant, int(2_500 * RUPEE * frac), "UPI", remark="purchase")

        ml = st["mule_layer"]
        mules: list[Account] = []
        for i in range(int(ml["count"])):
            bystander = i in ml.get("innocent_bystanders", [])
            age = int(self.rng.integers(200, 900)) if bystander else int(self.rng.integers(10, 60))
            m = self._new_account(ml["bank"], "savings", "mule", (start - timedelta(days=age)).date(),
                                  int(self.rng.integers(500, 3_000)) * RUPEE)
            if bystander:
                m.role = "mule"
                employer = self._pick(self.by_bank[ml["bank"]]["employer"])
                for d in range(0, int(self.bg["days_of_history"]), 30):
                    self._txn(self.hist_start + timedelta(days=d, hours=9, minutes=5), employer, m.account,
                              self._amount(38_000, 0.2), "NEFT", remark="SALARY")
            mules.append(m)
        groups = ml.get("shared_device_groups", [])
        grouped = {i for g in groups for i in g}
        for g in groups:
            dev = self._new_device()
            for i in g:
                mules[i].devices = [dev]
        for i, m in enumerate(mules):
            if i not in grouped:
                m.devices = [self._new_device()]

        onward = ml["onward"]
        layer2: list[Account] = []
        for b in onward["to_banks"]:
            for _ in range(2):
                a = self._new_account(b, "savings", "layer2", (start - timedelta(days=int(self.rng.integers(5, 40)))).date(),
                                      int(self.rng.integers(100, 1_000)) * RUPEE)
                a.devices = [self._new_device()]
                layer2.append(a)

        steps = st["steps"]
        s0 = steps[0]
        lo, _ = _parse_offset(s0["at"])
        amount0 = int(s0["amount_rupees"]) * RUPEE
        t0 = self._txn(start + timedelta(seconds=lo), victim.account, recv.account, amount0, s0["channel"],
                       remark=s0.get("remark"), typology="STORY", instance_id=inst)
        s1 = steps[1]
        lo, hi = _parse_offset(s1["at"])
        n = int(s1["count"])
        per = amount0 // n
        splits = [per] * (n - 1) + [amount0 - per * (n - 1)]
        inj = s1.get("remark_injection") or {}
        step1: list[Txn] = []
        for i, amt in enumerate(splits):
            ts = start + timedelta(seconds=lo + (hi - lo) * i / max(1, n - 1))
            remark = inj["text"] if inj and i == int(inj["index"]) else "transfer"
            step1.append(self._txn(ts, recv.account, mules[i].account, amt, s1["channel"], remark=remark,
                                   typology=Typology.FANOUT.value, instance_id=inst))
        layer_txns: list[Txn] = []
        cash_share = float(onward["cash_out_share"])
        within = int(onward["within_minutes"])
        for i, (m, t_in) in enumerate(zip(mules, step1)):
            cash = int(t_in.amount_paise * cash_share)
            fwd = t_in.amount_paise - cash
            # mules move money 3..`within` minutes after it lands: an early warning still finds some of it
            ts_c = t_in.ts + timedelta(minutes=float(self.rng.uniform(3, within)))
            ts_f = t_in.ts + timedelta(minutes=float(self.rng.uniform(3, within)))
            self._txn(ts_c, m.account, self.cash_sink[m.bank_id], cash, "CASH", remark="ATM",
                      typology=Typology.MULE_RING_SHARED_DEVICE.value, instance_id=inst)
            l2 = layer2[i % len(layer2)]
            layer_txns.append(self._txn(ts_f, m.account, l2.account, fwd, "IMPS", remark="loan repay",
                                        typology=Typology.RAPID_PASS_THROUGH.value, instance_id=inst))
        for l2 in layer2:
            ins = [t for t in layer_txns if t.to_account == l2.account]
            if not ins:
                continue
            ts = max(t.ts for t in ins) + timedelta(minutes=float(self.rng.uniform(3, within)))
            self._txn(ts, l2.account, self.cash_sink[l2.bank_id], sum(t.amount_paise for t in ins), "CASH",
                      remark="ATM", typology=Typology.RAPID_PASS_THROUGH.value, instance_id=inst)

        steps_map = {"step0": [t0], "step1": step1, "mule_layer": step1}
        acct_for = {"step0": victim.account, "step1": recv.account, "mule_layer": mules[0].account}
        alert_typos = {
            "step0": [],  # the victim is not a fraudster: alert is a protective flag
            "step1": [Typology.FANOUT.value, Typology.DORMANT_INFLOW.value],
            "mule_layer": [Typology.MULE_RING_SHARED_DEVICE.value],
        }
        for spec in self.sc["alerts"]:
            trig = steps_map[spec["trigger"]]
            ts = trig[0].ts + timedelta(seconds=int(spec["delay_s"]))
            al = self._alert(spec["bank"], acct_for[spec["trigger"]], spec["rule_id"], ts, trig, alert_typos[spec["trigger"]], inst)
            al["story"] = spec["trigger"]
        self.w.labels.append({
            "instance_id": inst, "typology": "STORY",
            "accounts": [victim.account, recv.account] + [m.account for m in mules] + [a.account for a in layer2],
            "_txns": [t0, *step1, *layer_txns],
        })
        self.w.story = {
            "victim": victim.account,
            "receiving": recv.account,
            "mules": [m.account for m in mules],
            "bystanders": [mules[i].account for i in ml.get("innocent_bystanders", [])],
            "layer2": [a.account for a in layer2],
            "step0_amount_paise": amount0,
            "_t0": t0,
        }

    # ------------------------------------------------------------ injected typologies (eval set)

    def _fresh(self, bank: str, age_days: int, opening_rupees: int, role: str = "typology") -> Account:
        a = self._new_account(bank, "savings", role, (self.start - timedelta(days=age_days)).date(), opening_rupees * RUPEE)
        a.devices = [self._new_device()]
        return a

    def _typologies(self) -> None:
        days = int(self.bg["days_of_history"])
        normals = {b: self.by_bank[b]["normal"] for b in BANKS}
        counts = self.sc.get("injected_typologies", {})
        for typ_name, count in counts.items():
            typ = Typology(typ_name)
            for _ in range(int(count)):
                bank = self._pick(BANKS)
                other = self._pick(BANKS)
                inst = self._instance(typ.value)
                base = self._rand_ts(10, days - 3)
                txns: list[Txn] = []
                src: Account
                if typ is Typology.FANOUT:
                    src = self._fresh(bank, 150, 5_000)
                    big = self._amount(800_000, 0.5)
                    txns.append(self._txn(base, self._pick(normals[other]), src.account, big, "IMPS", "investment", typ.value, inst))
                    k = int(self.rng.integers(6, 13))
                    for i in range(k):
                        to = self._fresh(self._pick(BANKS), 20, 200, "typology")
                        txns.append(self._txn(base + timedelta(minutes=2 + i * 2), src.account, to.account, big // k, "IMPS",
                                              "transfer", typ.value, inst))
                    alert_ts = txns[-1].ts + timedelta(minutes=1)
                elif typ is Typology.DORMANT_INFLOW:
                    src = self._fresh(bank, 400, 3_000)
                    old_ts = base - timedelta(days=int(self.rng.integers(70, 200)))
                    if old_ts < self.hist_start:
                        old_ts = self.hist_start + timedelta(days=1)
                    txns.append(self._txn(old_ts, src.account, self._pick(self.by_bank[bank]["merchant"]), 500 * RUPEE, "UPI",
                                          "purchase", None, None))
                    if base - old_ts < timedelta(days=60):
                        base = old_ts + timedelta(days=61)
                    txns.append(self._txn(base, self._pick(normals[other]), src.account, self._amount(900_000, 0.4), "IMPS",
                                          "refund", typ.value, inst))
                    alert_ts = base + timedelta(minutes=5)
                elif typ is Typology.RAPID_PASS_THROUGH:
                    src = self._fresh(bank, 90, 1_000)
                    amt = self._amount(500_000, 0.5)
                    out_to = self._fresh(other, 30, 100)
                    txns.append(self._txn(base, self._pick(normals[other]), src.account, amt, "IMPS", "payment", typ.value, inst))
                    txns.append(self._txn(base + timedelta(minutes=int(self.rng.integers(2, 9))), src.account, out_to.account,
                                          int(amt * 0.97), "IMPS", "payment", typ.value, inst))
                    alert_ts = txns[-1].ts + timedelta(minutes=1)
                elif typ is Typology.CIRCULAR_FLOW:
                    ring = [self._fresh(self._pick(BANKS), 200, 50_000) for _ in range(int(self.rng.integers(3, 5)))]
                    src = ring[0]
                    amt = self._amount(300_000, 0.3)
                    for i in range(len(ring)):
                        a, b = ring[i], ring[(i + 1) % len(ring)]
                        amt = int(amt * 0.99)
                        txns.append(self._txn(base + timedelta(minutes=20 * (i + 1)), a.account, b.account, amt, "NEFT",
                                              "invoice", typ.value, inst))
                    alert_ts = txns[-1].ts + timedelta(minutes=2)
                elif typ is Typology.STRUCTURING:
                    src = self._fresh(bank, 300, 10_000)
                    k = int(self.rng.integers(8, 15))
                    for i in range(k):
                        txns.append(self._txn(base + timedelta(minutes=25 * i), self._pick(normals[self._pick(BANKS)]), src.account,
                                              int(self.rng.integers(45_000, 49_900)) * RUPEE, "CASH" if i % 2 else "IMPS",
                                              "deposit", typ.value, inst))
                    alert_ts = txns[-1].ts + timedelta(minutes=5)
                else:  # MULE_RING_SHARED_DEVICE
                    dev = self._new_device()
                    collector = self._fresh(other, 60, 500)
                    ring = [self._fresh(bank, int(self.rng.integers(10, 45)), 200) for _ in range(int(self.rng.integers(4, 7)))]
                    for r in ring:
                        r.devices = [dev]
                    src = ring[0]
                    for i, r in enumerate(ring):
                        amt = self._amount(150_000, 0.4)
                        txns.append(self._txn(base + timedelta(minutes=3 * i), self._pick(normals[self._pick(BANKS)]), r.account,
                                              amt, "UPI", "gift", typ.value, inst))
                        txns.append(self._txn(base + timedelta(minutes=3 * i + 5), r.account, collector.account, int(amt * 0.98),
                                              "IMPS", "transfer", typ.value, inst))
                    alert_ts = txns[-1].ts + timedelta(minutes=2)
                rule_id, _ = RULE_FOR_TYPOLOGY[typ]
                al = self._alert(src.bank_id, src.account, rule_id, alert_ts, [t for t in txns if t.typology], [typ.value], inst)
                self.w.labels.append({"instance_id": inst, "typology": typ.value,
                                      "accounts": sorted({t.from_account for t in txns} | {t.to_account for t in txns}),
                                      "_txns": [t for t in txns if t.typology], "_alert": al})

    def _lookalikes(self) -> None:
        """Benign patterns that trip the same rules (false-positive alerts)."""
        la = self.bg.get("benign_lookalikes", {})
        days = int(self.bg["days_of_history"])
        for _ in range(int(la.get("payroll_fanout_accounts", 0))):
            bank = self._pick(BANKS)
            emp = self._new_account(bank, "business", "lookalike", (self.start - timedelta(days=2000)).date(), 3 * CRORE)
            staff = [self._pick(self.by_bank[bank]["normal"]) for _ in range(int(self.rng.integers(10, 25)))]
            base = self._rand_ts(20, days - 2).replace(hour=10, minute=0, second=0)
            txns = [self._txn(base + timedelta(seconds=30 * i), emp.account, s, self._amount(40_000, 0.3), "NEFT", "SALARY")
                    for i, s in enumerate(staff)]
            self._alert(bank, emp.account, "R-FANOUT-01", txns[-1].ts + timedelta(minutes=1), txns, [], None)
        for _ in range(int(la.get("festival_spike_accounts", 0))):
            bank = self._pick(BANKS)
            acct = self._pick(self.by_bank[bank]["normal"])
            ts = self._rand_ts(30, days - 2)
            t = self._txn(ts, self._pick(self.by_bank[self._pick(BANKS)]["normal"]), acct, self._amount(150_000, 0.3),
                          "UPI", "Diwali gift")
            self._alert(bank, acct, "R-DORMANT_INFLOW-01", ts + timedelta(minutes=5), [t], [], None)
        for _ in range(int(la.get("small_business_cycles", 0))):
            a = self._new_account(self._pick(BANKS), "current", "lookalike", (self.start - timedelta(days=1500)).date(), 20 * LAKH)
            b = self._new_account(self._pick(BANKS), "current", "lookalike", (self.start - timedelta(days=1500)).date(), 20 * LAKH)
            base = self._rand_ts(20, days - 3)
            t1 = self._txn(base, a.account, b.account, self._amount(200_000, 0.2), "NEFT", "invoice 1123")
            t2 = self._txn(base + timedelta(hours=3), b.account, a.account, int(t1.amount_paise * 0.6), "NEFT", "credit note")
            self._alert(a.bank_id, a.account, "R-CIRCULAR-01", t2.ts + timedelta(minutes=5), [t1, t2], [], None)

    # ------------------------------------------------------------ finalize

    def _finalize(self) -> None:
        w = self.w
        w.txns.sort(key=lambda t: (t.ts, t.order))
        for i, t in enumerate(w.txns, start=1):
            t.txn_id = f"TX-{i:07d}"
        # merchant settlements were placeholders (amount 0): settle the merchant's running balance down to ₹50k
        bal: dict[str, int] = {a: acc.opening_balance_paise for a, acc in w.accounts.items()}
        minbal: dict[str, int] = dict(bal)
        keep: list[Txn] = []
        for t in w.txns:
            if t.amount_paise == 0 and t.remark == "settlement":
                amt = bal[t.from_account] - 50_000 * RUPEE
                if amt <= 0:
                    continue
                t.amount_paise = amt
            bal[t.from_account] -= t.amount_paise
            bal[t.to_account] += t.amount_paise
            minbal[t.from_account] = min(minbal[t.from_account], bal[t.from_account])
            keep.append(t)
        w.txns = keep
        for i, t in enumerate(w.txns, start=1):
            t.txn_id = f"TX-{i:07d}"
        # top up opening balances so no background account ever goes negative (cash sinks excluded)
        for a, m in minbal.items():
            acc = w.accounts[a]
            if m < 0 and acc.role != "cash_sink":
                acc.opening_balance_paise += -m + 1_000 * RUPEE
        w.alerts.sort(key=lambda a: a["triggered_at"])
        for i, a in enumerate(w.alerts, start=1):
            a["alert_id"] = f"ALERT-{i:04d}"
            a["trigger_txn_ids"] = [t.txn_id for t in a.pop("_trigger")]
            a["triggered_at"] = _iso(a["triggered_at"])
        for lab in w.labels:
            lab["txn_ids"] = [t.txn_id for t in lab.pop("_txns")]
            al = lab.pop("_alert", None)
            lab["alert_id"] = al["alert_id"] if al else None
        story_alerts = {a["story"]: a["alert_id"] for a in w.alerts if "story" in a}
        w.story["alerts"] = story_alerts
        w.story["step0_txn_id"] = w.story.pop("_t0").txn_id


    # ------------------------------------------------------------ past cases (retrieval corpus)

    def _past_cases(self) -> None:
        from fraudlens.scoring.features import vector

        pc = self.sc.get("past_cases", {})
        n = int(pc.get("count", 0))
        holdout = float(pc.get("holdout_share", 0.2))
        kinds = list(CASE_TEMPLATES)
        weights = np.array([3, 2, 2, 1, 1.5, 2, 1.5, 1.5, 1.0])
        weights = weights / weights.sum()
        for i in range(1, n + 1):
            kind = kinds[int(self.rng.choice(len(kinds), p=weights))]
            raw: dict[str, Any] = {}
            for f, (lo, hi) in CASE_TEMPLATES[kind].items():
                v = float(self.rng.uniform(lo, hi)) if hi > lo else float(lo)
                raw[f] = round(v, 3) if f in ("inflow_ratio", "traced_share") else int(round(v))
            fraud = not kind.startswith("NONE")
            r = self.rng.random()
            if fraud:
                outcome = "confirmed_fraud" if r < 0.85 else ("inconclusive" if r < 0.95 else "false_positive")
            else:
                outcome = "false_positive" if r < 0.9 else "inconclusive"
            summary = CASE_SUMMARIES[kind].format(r=raw["fanout_recipients"], d=raw["days_dormant"],
                                                  t=int(raw["traced_share"] * 100), n=raw["near_threshold"],
                                                  s=raw["shared_accounts"] + 1)
            notes = CASE_NOTES[outcome]
            self.w.cases.append({
                "case_id": f"C-{i:04d}",
                "typologies": [kind] if fraud else [],
                "template": kind,
                "outcome": outcome,
                "summary": summary,
                "analyst_note": notes[int(self.rng.integers(0, len(notes)))],
                "features": raw,
                "vector": [round(x, 6) for x in vector(raw)],
                "holdout": bool(self.rng.random() < holdout),
            })


# ---------------------------------------------------------------- write


def write_world(w: World, out_dir: Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    acc_path = out_dir / "accounts.csv"
    with acc_path.open("w", newline="", encoding="utf-8") as f:
        wr = csv.writer(f)
        wr.writerow(["account", "bank_id", "customer", "ifsc", "account_no", "opened_on", "kind", "role",
                     "opening_balance_paise", "devices"])
        for a in w.accounts.values():
            wr.writerow([a.account, a.bank_id, a.customer, a.ifsc, a.account_no, a.opened_on.isoformat(), a.kind, a.role,
                         a.opening_balance_paise, ";".join(a.devices)])
    tx_path = out_dir / "transfers.csv"
    with tx_path.open("w", newline="", encoding="utf-8") as f:
        wr = csv.writer(f)
        wr.writerow(["seq", "txn_id", "ts", "from_account", "to_account", "from_bank", "to_bank", "amount_paise",
                     "channel", "remark", "typology", "instance_id"])
        for i, t in enumerate(w.txns, start=1):
            wr.writerow([i, t.txn_id, _iso(t.ts), t.from_account, t.to_account, w.accounts[t.from_account].bank_id,
                         w.accounts[t.to_account].bank_id, t.amount_paise, t.channel, t.remark or "", t.typology or "",
                         t.instance_id or ""])
    (out_dir / "alerts.json").write_text(json.dumps(w.alerts, indent=1), encoding="utf-8")
    (out_dir / "labels.json").write_text(json.dumps(w.labels, indent=1), encoding="utf-8")
    (out_dir / "cases.json").write_text(json.dumps(w.cases, indent=1, ensure_ascii=False), encoding="utf-8")
    h = hashlib.sha256()
    for p in (acc_path, tx_path):
        h.update(p.read_bytes())
    meta = {
        "scenario_id": w.scenario_id,
        "seed": w.seed,
        "start": _iso(w.start),
        "story": w.story,
        "data_snapshot_hash": h.hexdigest(),
        "counts": {"accounts": len(w.accounts), "transfers": len(w.txns), "alerts": len(w.alerts),
                   "typology_instances": len(w.labels), "past_cases": len(w.cases)},
    }
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    _write_duckdb(out_dir)
    return meta


def _write_duckdb(out_dir: Path) -> None:
    import duckdb

    db = out_dir / "fraudlens.duckdb"
    if db.exists():
        db.unlink()
    con = duckdb.connect(str(db))
    opts = "header=true, all_varchar=true, delim=',', quote='\"', escape='\"'"
    acc_csv = (out_dir / "accounts.csv").as_posix()
    tx_csv = (out_dir / "transfers.csv").as_posix()
    try:
        con.execute(f"CREATE TABLE accounts AS SELECT * FROM read_csv('{acc_csv}', {opts})")
        con.execute(
            "CREATE TABLE transfers AS SELECT seq::BIGINT AS seq, txn_id, ts::TIMESTAMPTZ AS ts, from_account, "
            "to_account, from_bank, to_bank, amount_paise::BIGINT AS amount_paise, channel, remark, typology, "
            f"instance_id FROM read_csv('{tx_csv}', {opts})"
        )
    finally:
        con.close()


def load_scenario(path: str | Path) -> dict[str, Any]:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def generate(scenario_path: str | Path, out_root: str | Path = "data", seed: int | None = None,
             overrides: dict[str, Any] | None = None) -> tuple[Path, dict[str, Any]]:
    sc = load_scenario(scenario_path)
    w = Generator(sc, seed=seed, overrides=overrides).build()
    out = Path(out_root) / sc["scenario_id"]
    return out, write_world(w, out)
