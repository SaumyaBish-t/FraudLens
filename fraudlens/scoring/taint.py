"""Pro-rata taint propagation (the FraudLens default taint rule).

When tainted money enters an account it mixes with the existing balance. Every later
outflow carries taint in proportion to the account's tainted share at that moment:

    tainted_out = amount * tainted_balance / balance_before_outflow

Clean inflows dilute the tainted share; nothing is ever "created". Conservation holds:
    root_tainted == sum(residual taint left in visible accounts) + sum(taint that left the view)

Simulation is limited to the accounts one bank can see. Taint that moves to another bank
is recorded as an exit hop and stops there (that bank continues with its own trace).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # avoid an import cycle with fraudlens.tools
    from fraudlens.tools.store import BankView, TxnRow


@dataclass(frozen=True, slots=True)
class TaintHop:
    txn: TxnRow
    tainted_paise: int
    depth: int  # 1 = first hop from the root


@dataclass
class TaintResult:
    root_account: str
    root_txn: TxnRow
    root_tainted_paise: int
    start: datetime
    end: datetime
    max_depth: int
    hops: list[TaintHop] = field(default_factory=list)
    residual: dict[str, int] = field(default_factory=dict)  # own-bank accounts still holding taint
    depth_of: dict[str, int] = field(default_factory=dict)
    depth_capped: set[str] = field(default_factory=set)  # accounts whose onward flow was not followed
    bank_id: str = ""
    window_end: datetime | None = None  # set when the trace window closed before as_of (trail may continue)

    @property
    def exited_paise(self) -> int:
        """Taint that left this bank's view (moved to another bank)."""
        return sum(h.tainted_paise for h in self.hops if h.txn.to_bank != self.bank_id)


def simulate(view: BankView, root_account: str, root_txn: TxnRow, end: datetime, max_depth: int) -> TaintResult:
    """Run pro-rata taint from ``root_txn`` until ``end`` over accounts visible to ``view``.

    If ``root_txn`` is an inflow to ``root_account`` the taint starts inside it (depth 0).
    If it is an outflow, the transfer itself is the first tainted hop.
    """
    store = view.store
    own = view.bank_id
    res = TaintResult(root_account=root_account, root_txn=root_txn, root_tainted_paise=root_txn.amount_paise,
                      start=root_txn.ts, end=end, max_depth=max_depth, bank_id=own)
    tainted: dict[str, int] = {}

    def enter(account: str, amount: int, depth: int) -> None:
        if amount <= 0:
            return
        if store.accounts[account].bank_id != own:
            return
        tainted[account] = tainted.get(account, 0) + amount
        res.depth_of[account] = min(depth, res.depth_of.get(account, depth))

    if root_txn.to_account == root_account:
        enter(root_account, root_txn.amount_paise, 0)
    elif root_txn.from_account == root_account:
        res.hops.append(TaintHop(root_txn, root_txn.amount_paise, 1))
        enter(root_txn.to_account, root_txn.amount_paise, 1)
    else:
        raise ValueError("root transaction does not touch the root account")

    for t in store.txns_between(root_txn.ts, end):
        if t.seq <= root_txn.seq:
            continue
        src = t.from_account
        held = tainted.get(src, 0)
        if held <= 0:
            continue
        d = res.depth_of[src]
        if d >= max_depth:
            res.depth_capped.add(src)
            continue
        bal = store.balance_before(src, t.seq)
        if bal <= 0:
            continue
        out = min(held, t.amount_paise, (t.amount_paise * held + bal // 2) // bal)  # rounded pro-rata share
        if out <= 0:
            continue
        tainted[src] = held - out
        res.hops.append(TaintHop(t, out, d + 1))
        enter(t.to_account, out, d + 1)

    res.residual = {a: v for a, v in tainted.items() if v > 0}
    return res
