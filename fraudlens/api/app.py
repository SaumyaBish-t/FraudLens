"""HTTP API for the analyst UI.

Run:  uv run fraudlens serve            (or: uv run uvicorn fraudlens.api.app:app --port 8000)

The UI never sees real identifiers or the consortium key: fingerprints and hold amounts are
computed here; ledger writes go through the gateway with the bank's MSP and the analyst id.
Live ledger events: the UI subscribes to the gateway's SSE stream directly (GET /config tells it where).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from fraudlens.agent.investigate import InvestigationBundle, investigate, manifest_hash
from fraudlens.agent.llm_port import LLM, from_env
from fraudlens.contracts.claims import ActionType
from fraudlens.contracts.common import BankId, msp_of
from fraudlens.contracts.crypto import merkle_proof, sha256_hex
from fraudlens.contracts.tools import ToolName, TruncatedReason
from fraudlens.fmt import rupees
from fraudlens.ledger_client import (
    LedgerClient,
    LedgerRejected,
    LedgerUnavailable,
    account_fingerprint,
    consortium_key,
)
from fraudlens.tools import Store
from fraudlens.tools.store import parse_ts

ALERT_SALT = os.environ.get("ALERT_REF_SALT", "fraudlens-demo-salt")
HOLD_ACK_MINUTES = 30
HOLD_EXPIRY_DAYS = 30


def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass
class State:
    store: Store
    llm: LLM
    ledger: Any | None
    cache: dict[tuple, InvestigationBundle] = field(default_factory=dict)
    cases: dict[str, str] = field(default_factory=dict)  # alert_id -> ledger case_id
    hold_accounts: dict[str, str] = field(default_factory=dict)  # hold_id -> account token (requesting bank's view)
    fp_index: dict[str, dict[str, str]] = field(default_factory=dict)  # bank -> fingerprint -> account

    def scenario_now(self) -> datetime:
        """Demo clock for balances: FRAUDLENS_NOW, else the latest story alert time."""
        if os.environ.get("FRAUDLENS_NOW"):
            return parse_ts(os.environ["FRAUDLENS_NOW"])
        ids = self.store.meta["story"]["alerts"].values()
        return max(parse_ts(self.store.alert_by_id[i]["triggered_at"]) for i in ids)

    def fingerprint_owner(self, bank: str, fp: str) -> str | None:
        if bank not in self.fp_index:
            self.fp_index[bank] = {account_fingerprint(self.store, a): a for a, acc in self.store.accounts.items()
                                   if acc.bank_id == bank and acc.kind != "cash_sink"}
        return self.fp_index[bank].get(fp)


class InvestigateReq(BaseModel):
    alert_id: str = Field(pattern=r"^ALERT-\d{4,6}$")
    fault_inject: bool = False
    use_model: bool = True
    refresh: bool = False


class DecisionReq(BaseModel):
    alert_id: str = Field(pattern=r"^ALERT-\d{4,6}$")
    analyst: str = Field(default="", pattern=r"^[\w.-]{0,64}$")
    reason: str = Field(default="", max_length=300)


class HoldActionReq(BaseModel):
    hold_id: str = Field(pattern=r"^H-[0-9a-f]{12}$")
    bank: BankId
    analyst: str = Field(default="", pattern=r"^[\w.-]{0,64}$")
    reason: str = Field(default="", max_length=300)


def _actor(bank: str, analyst: str) -> str:
    return f"analyst:{analyst or bank.lower() + '-analyst-01'}"


def build_graph(b: InvestigationBundle, store: Store) -> dict[str, Any]:
    """Cytoscape-ready nodes/edges from the bundle's own (bank-scoped) tool outputs."""
    bank = b.result.bank_id.value
    nodes: dict[str, dict] = {}
    edges: dict[str, dict] = {}

    def node(acct: str, bank_id: str):
        if acct not in nodes:
            kind = "cash" if store.accounts[acct].kind == "cash_sink" else "account"
            nodes[acct] = {"id": acct, "label": "Cash withdrawal" if kind == "cash" else acct, "bank": bank_id,
                           "own": bank_id == bank, "kind": kind, "alert": acct == b.result.tool_calls[0].data.account}

    for r in b.result.tool_calls:
        if r.tool is ToolName.TRACE_FUNDS:
            for p in r.data.paths:
                for h in p.hops:
                    node(h.from_account, store.accounts[h.from_account].bank_id)
                    node(h.to_account, h.to_bank_id.value)
                    edges[h.txn_id] = {"id": h.txn_id, "source": h.from_account, "target": h.to_account,
                                       "amount_paise": h.amount_paise, "tainted_paise": h.tainted_amount_paise,
                                       "share": h.share, "ts": h.ts.isoformat(), "label": rupees(h.tainted_amount_paise),
                                       "crosses_bank": h.to_bank_id.value != bank}
            if r.data.root_txn_id not in edges and r.data.root_txn_id in store.by_id:
                t = store.by_id[r.data.root_txn_id]
                node(t.from_account, t.from_bank)
                node(t.to_account, t.to_bank)
                edges[t.txn_id] = {"id": t.txn_id, "source": t.from_account, "target": t.to_account,
                                   "amount_paise": t.amount_paise, "tainted_paise": t.amount_paise, "share": 1.0,
                                   "ts": t.ts.isoformat(), "label": rupees(t.amount_paise), "crosses_bank": t.from_bank != bank,
                                   "root": True}
    exits = sorted({p.exits_to_bank.value for r in b.result.tool_calls if r.tool is ToolName.TRACE_FUNDS
                    for p in r.data.paths if p.truncated_reason is TruncatedReason.BANK_BOUNDARY and p.exits_to_bank})
    return {"bank": bank, "nodes": list(nodes.values()), "edges": list(edges.values()), "exits": exits}


def create_app(data_dir: str | Path | None = None, llm: LLM | None = None, ledger: Any | None = "auto") -> FastAPI:
    data_dir = data_dir or os.environ.get("FRAUDLENS_DATA", "data/rs5_8cr")
    llm = llm or from_env()
    if ledger == "auto":
        lc = LedgerClient()
        ledger = lc if lc.health() else None
    st = State(store=Store(data_dir), llm=llm, ledger=ledger)
    app = FastAPI(title="FraudLens API", version="0.2.0")
    app.add_middleware(CORSMiddleware, allow_origins=os.environ.get("UI_ORIGINS", "http://localhost:5173").split(","),
                       allow_methods=["*"], allow_headers=["*"])
    app.state.fl = st

    def bundle_for(alert_id: str) -> InvestigationBundle:
        hits = [b for (aid, *_), b in st.cache.items() if aid == alert_id]
        if not hits:
            raise HTTPException(404, f"{alert_id} has not been investigated yet")
        return hits[-1]

    def need_ledger():
        if st.ledger is None:
            raise HTTPException(503, "ledger gateway not running (cd ledger; npm run gateway)")
        return st.ledger

    def ledger_call(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except LedgerRejected as e:
            raise HTTPException(e.status, e.body.get("message", "rejected")) from e
        except LedgerUnavailable as e:
            raise HTTPException(503, str(e)) from e

    @app.get("/api/health")
    def health():
        return {"ok": True}

    @app.get("/api/config")
    def config():
        _, demo_key = consortium_key()
        return {
            "banks": [b.value for b in BankId],
            "gateway_url": getattr(st.ledger, "base_url", None),
            "ledger": st.ledger is not None,
            "auto_signal": os.environ.get("AUTO_SIGNAL", "threshold"),
            "auto_signal_tau": float(os.environ.get("AUTO_SIGNAL_TAU", "0.70")),
            "llm_providers": [p.name for p in st.llm.providers],
            "demo_mode": st.llm.mode,
            "demo_key": demo_key,
            "story": {k: v for k, v in st.store.meta["story"]["alerts"].items()},
            "scenario_now": _iso(st.scenario_now()),
        }

    @app.get("/api/alerts")
    def alerts(bank: BankId = Query(...)):
        story = {v: k for k, v in st.store.meta["story"]["alerts"].items()}
        out = []
        for a in st.store.alerts:
            if a["bank_id"] != bank.value:
                continue
            cached = next((b for (aid, *_), b in st.cache.items() if aid == a["alert_id"]), None)
            out.append({
                "alert_id": a["alert_id"], "bank_id": a["bank_id"], "account": a["account"], "rule_id": a["rule_id"],
                "rule_name": a["rule_name"], "triggered_at": a["triggered_at"], "demo": a["alert_id"] in story,
                "investigated": cached is not None,
                "risk_score": cached.result.risk_score if cached else None,
                "risk_level": cached.result.risk_level.value if cached else None,
            })
        out.sort(key=lambda x: (not x["demo"], x["triggered_at"]), reverse=False)
        demo = [x for x in out if x["demo"]]
        rest = sorted([x for x in out if not x["demo"]], key=lambda x: x["triggered_at"], reverse=True)
        return demo + rest

    @app.post("/api/investigations")
    def run_investigation(req: InvestigateReq):
        if req.alert_id not in st.store.alert_by_id:
            raise HTTPException(404, "unknown alert")
        key = (req.alert_id, req.fault_inject, req.use_model)
        if req.refresh or key not in st.cache:
            st.cache[key] = investigate(st.store, req.alert_id, st.llm, ledger=st.ledger, fault_inject=req.fault_inject,
                                        use_model_narrative=req.use_model)
        b = st.cache[key]
        return {"result": b.result.model_dump(mode="json"), "extras": b.extras(), "graph": build_graph(b, st.store),
                "ledger_case_id": st.cases.get(req.alert_id)}

    @app.get("/api/investigations/{alert_id}/proof/{index}")
    def proof(alert_id: str, index: int):
        b = bundle_for(alert_id)
        if not 0 <= index < len(b.evidence_items):
            raise HTTPException(404, "no such evidence item")
        return {"root": b.result.manifest.evidence_merkle_root, "index": index, "item": b.evidence_items[index],
                "proof": merkle_proof(b.evidence_items, index), "leaf_count": len(b.evidence_items)}

    # ------------------------------------------------------------ analyst decisions -> ledger

    def ensure_case(b: InvestigationBundle, bank: str, actor: str) -> str:
        led = need_ledger()
        aid = b.result.alert_id
        if aid not in st.cases:
            c = ledger_call(led.open_case, bank, actor, sha256_hex(f"{aid}|{ALERT_SALT}".encode()))
            case_id = c["case"]["case_id"]
            ledger_call(led.anchor, bank, actor, case_id, b.result.manifest.evidence_merkle_root, manifest_hash(b.result),
                        len(b.evidence_items))
            st.cases[aid] = case_id
        return st.cases[aid]

    @app.post("/api/decisions/hold")
    def decide_hold(req: DecisionReq):
        b = bundle_for(req.alert_id)
        bank = b.result.bank_id.value
        actor = _actor(bank, req.analyst)
        if b.result.recommended_action.type is not ActionType.REQUEST_PARTIAL_HOLD:
            raise HTTPException(409, "the investigation does not recommend a partial hold")
        led = need_ledger()
        case_id = ensure_case(b, bank, actor)
        now = datetime.now(timezone.utc)
        internal, requested = [], []
        for h in b.result.recommended_action.holds:
            if h.bank_id.value == bank:
                internal.append({"account": h.account, "amount_paise": h.hold_amount_paise,
                                 "note": "lien marked in own core banking (not a ledger request)"})
                continue
            r = ledger_call(led.request_hold, bank, actor, case_id, h.bank_id, account_fingerprint(st.store, h.account),
                            h.hold_amount_paise, _iso(now + timedelta(days=HOLD_EXPIRY_DAYS)),
                            _iso(now + timedelta(minutes=HOLD_ACK_MINUTES)))
            requested.append({"hold_id": r["hold"]["hold_id"], "account": h.account, "bank": h.bank_id.value,
                              "amount_paise": h.hold_amount_paise})
            st.hold_accounts[r["hold"]["hold_id"]] = h.account
        return {"case_id": case_id, "internal": internal, "requested": requested}

    @app.post("/api/decisions/escalate")
    def decide_escalate(req: DecisionReq):
        b = bundle_for(req.alert_id)
        bank = b.result.bank_id.value
        actor = _actor(bank, req.analyst)
        case_id = ensure_case(b, bank, actor)
        r = ledger_call(need_ledger().escalate, bank, actor, case_id, req.reason or "escalated by analyst")
        return {"case_id": case_id, "state": r["case"]["state"]}

    @app.post("/api/decisions/dismiss")
    def decide_dismiss(req: DecisionReq):
        b = bundle_for(req.alert_id)
        return {"alert_id": b.result.alert_id, "dismissed": True, "analyst": _actor(b.result.bank_id.value, req.analyst),
                "note": "logged locally; nothing is written to the shared ledger for a dismissal"}

    # ------------------------------------------------------------ counterparty inbox

    @app.get("/api/holds/incoming")
    def incoming(bank: BankId = Query(...)):
        led = need_ledger()
        rows = ledger_call(led.list_holds, bank)
        msp = msp_of(bank)
        out = []
        for h in rows:
            if h["holding_msp"] != msp:
                continue
            acct = st.fingerprint_owner(bank.value, h["account_fingerprint"])
            bal = max(0, st.store.balance_at(acct, st.scenario_now())) if acct else None
            out.append({**h, "account": acct, "balance_paise": bal,
                        "holdable_paise": min(h["amount_paise"], bal) if bal is not None else None})
        return out

    @app.post("/api/holds/{action}")
    def hold_action(action: str, req: HoldActionReq):
        if action not in ("ack", "reject", "release"):
            raise HTTPException(404, "unknown action")
        if action == "reject" and not req.reason:
            raise HTTPException(400, "a reason is required to reject")
        body: dict[str, Any] | None = {"reason": req.reason} if action == "reject" else None
        if action == "ack":
            # hold what is actually there: min(requested, current balance of the matched account)
            h = next((x for x in ledger_call(need_ledger().list_holds, req.bank) if x["hold_id"] == req.hold_id), None)
            if h is not None:
                acct = st.fingerprint_owner(req.bank.value, h["account_fingerprint"])
                if acct:
                    bal = max(0, st.store.balance_at(acct, st.scenario_now()))
                    held = min(h["amount_paise"], bal)
                    if held <= 0:
                        raise HTTPException(409, "nothing left to hold on this account; reject with a reason instead")
                    body = {"held_amount_paise": held}
        r = ledger_call(need_ledger().hold_action, req.bank, _actor(req.bank.value, req.analyst), req.hold_id, action, body)
        return r

    @app.get("/api/ledger/cases/{case_id}")
    def ledger_case(case_id: str):
        led = need_ledger()
        c = ledger_call(led.get_case, case_id)
        accounts = {h["hold_id"]: st.hold_accounts.get(h["hold_id"]) for h in c.get("holds", [])}
        alert_id = next((a for a, cid in st.cases.items() if cid == case_id), None)
        return {"case": c, "history": ledger_call(led.history, case_id), "accounts": accounts, "alert_id": alert_id}

    @app.get("/api/accounts/{account}/as-of")
    def balance(account: str, ts: str):
        if account not in st.store.accounts:
            raise HTTPException(404, "unknown account")
        return {"account": account, "balance_paise": st.store.balance_at(account, parse_ts(ts))}

    return app


def _lazy_app() -> FastAPI:
    return create_app()


class _Lazy:
    """`uvicorn fraudlens.api.app:app` builds the app on first use (after .env is loaded)."""

    _app: FastAPI | None = None

    async def __call__(self, scope, receive, send):
        if self._app is None:
            self._app = _lazy_app()
        await self._app(scope, receive, send)


app = _Lazy()
