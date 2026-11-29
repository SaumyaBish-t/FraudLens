"""In-memory transaction store loaded from a generated data directory.

Bank partitioning lives here: ``BankView`` only exposes accounts of one bank and the
transfers that touch them. Tools must go through a BankView, never the raw store.
"""

from __future__ import annotations

import bisect
import csv
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import cached_property
from pathlib import Path
from typing import Any


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


@dataclass(frozen=True, slots=True)
class TxnRow:
    seq: int
    txn_id: str
    ts: datetime
    from_account: str
    to_account: str
    from_bank: str
    to_bank: str
    amount_paise: int
    channel: str
    remark: str
    typology: str
    instance_id: str


@dataclass(slots=True)
class AccountRow:
    account: str
    bank_id: str
    customer: str
    ifsc: str
    account_no: str
    opened_on: date
    kind: str
    role: str
    opening_balance_paise: int
    devices: list[str]
    seqs: list[int] = field(default_factory=list)  # seqs of txns touching this account, ascending
    cum: list[int] = field(default_factory=list)  # balance after each txn in seqs


class Store:
    def __init__(self, data_dir: str | Path):
        self.dir = Path(data_dir)
        self.meta: dict[str, Any] = json.loads((self.dir / "meta.json").read_text(encoding="utf-8"))
        self.accounts: dict[str, AccountRow] = {}
        with (self.dir / "accounts.csv").open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                self.accounts[r["account"]] = AccountRow(
                    account=r["account"], bank_id=r["bank_id"], customer=r["customer"], ifsc=r["ifsc"],
                    account_no=r["account_no"], opened_on=date.fromisoformat(r["opened_on"]), kind=r["kind"],
                    role=r["role"], opening_balance_paise=int(r["opening_balance_paise"]),
                    devices=[d for d in r["devices"].split(";") if d],
                )
        self.txns: list[TxnRow] = []
        with (self.dir / "transfers.csv").open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                self.txns.append(TxnRow(
                    seq=int(r["seq"]), txn_id=r["txn_id"], ts=parse_ts(r["ts"]), from_account=r["from_account"],
                    to_account=r["to_account"], from_bank=r["from_bank"], to_bank=r["to_bank"],
                    amount_paise=int(r["amount_paise"]), channel=r["channel"], remark=r["remark"],
                    typology=r["typology"], instance_id=r["instance_id"],
                ))
        self.by_seq = {t.seq: t for t in self.txns}
        self.by_id = {t.txn_id: t for t in self.txns}
        self._ts_list = [t.ts for t in self.txns]
        bal = {a: acc.opening_balance_paise for a, acc in self.accounts.items()}
        for t in self.txns:
            for acct, delta in ((t.from_account, -t.amount_paise), (t.to_account, t.amount_paise)):
                bal[acct] += delta
                row = self.accounts[acct]
                row.seqs.append(t.seq)
                row.cum.append(bal[acct])
        self.alerts: list[dict[str, Any]] = json.loads((self.dir / "alerts.json").read_text(encoding="utf-8"))
        self.labels: list[dict[str, Any]] = json.loads((self.dir / "labels.json").read_text(encoding="utf-8"))
        self.alert_by_id = {a["alert_id"]: a for a in self.alerts}
        cases_path = self.dir / "cases.json"
        self.cases: list[dict[str, Any]] = json.loads(cases_path.read_text(encoding="utf-8")) if cases_path.exists() else []
        self.case_by_id = {c["case_id"]: c for c in self.cases}
        self.device_index: dict[str, list[str]] = {}
        for acc in self.accounts.values():
            for d in acc.devices:
                self.device_index.setdefault(d, []).append(acc.account)

    # ------------------------------------------------------------ queries

    def balance_before(self, account: str, seq: int) -> int:
        """Balance just before txn ``seq`` (exclusive)."""
        row = self.accounts[account]
        i = bisect.bisect_left(row.seqs, seq)
        return row.opening_balance_paise if i == 0 else row.cum[i - 1]

    def balance_at(self, account: str, ts: datetime) -> int:
        """Balance after all txns with timestamp <= ts."""
        return self.balance_before(account, self.last_seq_at(ts) + 1)

    def last_seq_at(self, ts: datetime) -> int:
        i = bisect.bisect_right(self._ts_list, ts)
        return self.txns[i - 1].seq if i else 0

    def txns_of(self, account: str, start: datetime | None = None, end: datetime | None = None) -> list[TxnRow]:
        row = self.accounts[account]
        out = [self.by_seq[s] for s in row.seqs]
        if start is not None:
            out = [t for t in out if t.ts >= start]
        if end is not None:
            out = [t for t in out if t.ts <= end]
        return out

    def txns_between(self, start: datetime, end: datetime) -> list[TxnRow]:
        lo = bisect.bisect_left(self._ts_list, start)
        hi = bisect.bisect_right(self._ts_list, end)
        return self.txns[lo:hi]

    def view(self, bank_id: str) -> BankView:
        return BankView(self, bank_id)

    @cached_property
    def snapshot_hash(self) -> str:
        return self.meta["data_snapshot_hash"]


class OutOfScope(LookupError):
    """Raised when a bank asks about something it cannot see."""


class BankView:
    """What one bank can see: its own accounts and every transfer touching them."""

    def __init__(self, store: Store, bank_id: str):
        self.store = store
        self.bank_id = bank_id

    def owns(self, account: str) -> bool:
        acc = self.store.accounts.get(account)
        return acc is not None and acc.bank_id == self.bank_id

    def account(self, account: str) -> AccountRow:
        if not self.owns(account):
            raise OutOfScope(f"{account} is not an account of {self.bank_id}")
        return self.store.accounts[account]

    def bank_of_counterparty(self, account: str) -> str:
        """A bank sees the counterparty's bank (IFSC) on any transfer it is party to."""
        return self.store.accounts[account].bank_id

    def visible(self, t: TxnRow) -> bool:
        return t.from_bank == self.bank_id or t.to_bank == self.bank_id

    def txn(self, txn_id: str) -> TxnRow:
        t = self.store.by_id.get(txn_id)
        if t is None or not self.visible(t):
            raise OutOfScope(f"{txn_id} is not visible to {self.bank_id}")
        return t

    def txns_of(self, account: str, start: datetime | None = None, end: datetime | None = None) -> list[TxnRow]:
        self.account(account)
        return self.store.txns_of(account, start, end)

    def alert(self, alert_id: str) -> dict[str, Any]:
        a = self.store.alert_by_id.get(alert_id)
        if a is None or a["bank_id"] != self.bank_id:
            raise OutOfScope(f"{alert_id} is not an alert of {self.bank_id}")
        return a
