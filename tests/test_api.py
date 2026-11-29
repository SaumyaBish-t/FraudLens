"""API tests with a small in-memory ledger fake (the TS gateway has its own tests)."""

from __future__ import annotations

import itertools

import pytest
from fastapi.testclient import TestClient

from fraudlens.agent.llm_port import LLM
from fraudlens.api.app import create_app


class MiniLedger:
    """Just enough of the gateway's behaviour for the API flow."""

    base_url = "http://fake-gateway"

    def __init__(self):
        self.ids = itertools.count(1)
        self.cases, self.holds, self.signals, self.events = {}, {}, {}, []

    def _id(self, p):
        return f"{p}{next(self.ids):012x}"

    def open_case(self, bank, actor, ref):
        cid = self._id("LC-")
        self.cases[cid] = {"case_id": cid, "opened_by": f"{bank}MSP", "state": "OPENED", "hold_ids": []}
        self.events.append(("CaseOpened", cid))
        return {"case": self.cases[cid]}

    def anchor(self, bank, actor, cid, root, mh, n):
        self.cases[cid]["state"] = "EVIDENCE_ANCHORED"
        self.events.append(("EvidenceAnchored", cid, root, n))
        return {"anchor": {}}

    def request_hold(self, bank, actor, cid, holding, fp, amount, expiry, deadline):
        hid = self._id("H-")
        self.holds[hid] = {"hold_id": hid, "case_id": cid, "requesting_msp": f"{bank}MSP",
                           "holding_msp": f"{holding.value}MSP", "account_fingerprint": fp, "amount_paise": amount,
                           "state": "REQUESTED", "expiry_at": expiry, "ack_deadline_at": deadline, "reason": None,
                           "release_approvals": []}
        self.cases[cid]["state"] = "HOLDS_ACTIVE"
        return {"hold": self.holds[hid]}

    def list_holds(self, bank):
        msp = f"{bank.value}MSP"
        return [h for h in self.holds.values() if msp in (h["requesting_msp"], h["holding_msp"])]

    def hold_action(self, bank, actor, hid, action, body=None):
        h = self.holds[hid]
        if f"{bank.value}MSP" != h["holding_msp"]:
            from fraudlens.ledger_client import LedgerRejected

            raise LedgerRejected(403, {"error": "FORBIDDEN", "message": "only the holder"})
        h["state"] = {"ack": "ACKED", "reject": "REJECTED"}.get(action, h["state"])
        if action == "ack":
            h["held_amount_paise"] = (body or {}).get("held_amount_paise", h["amount_paise"])
        return {"hold": h}

    def escalate(self, bank, actor, cid, reason):
        self.cases[cid]["state"] = "ESCALATED"
        return {"case": self.cases[cid]}

    def get_case(self, cid):
        return {"case": self.cases[cid], "holds": [h for h in self.holds.values() if h["case_id"] == cid], "anchors": []}

    def history(self, cid):
        return [e for e in self.events if e[1] == cid]

    def lookup_signal(self, bank, actor, fp):
        return {"signals": self.signals.get(fp, [])}

    def share_signal(self, bank, actor, target, fp, typology, band):
        sid = self._id("S-")
        self.signals.setdefault(fp, []).append({"signal_id": sid, "fingerprint": fp, "epoch": "2026-12", "typology": typology,
                                                "score_band": band, "source_msp": f"{bank.value}MSP",
                                                "ts": "2026-12-01T10:05:00Z"})
        return {"signal_id": sid}


@pytest.fixture()
def client(small_world, monkeypatch):
    monkeypatch.setenv("AUTO_SIGNAL", "threshold")
    led = MiniLedger()
    app = create_app(small_world.dir, llm=LLM([]), ledger=led)
    return TestClient(app), led, small_world


def test_alert_queue_is_bank_scoped_and_hides_labels(client):
    c, _, w = client
    rows = c.get("/api/alerts", params={"bank": "BankB"}).json()
    assert rows and all(r["bank_id"] == "BankB" for r in rows)
    assert rows[0]["demo"] is True
    assert "label" not in rows[0]
    assert c.get("/api/alerts", params={"bank": "Nope"}).status_code == 422


def test_investigate_returns_result_graph_and_extras(client):
    c, led, w = client
    aid = w.meta["story"]["alerts"]["step1"]
    body = c.post("/api/investigations", json={"alert_id": aid, "use_model": False}).json()
    assert body["result"]["recommended_action"]["type"] == "request_partial_hold"
    g = body["graph"]
    assert g["exits"] == ["CoopBank"] and any(n["alert"] for n in g["nodes"])
    assert any(e.get("root") for e in g["edges"])
    assert body["extras"]["risk"]["fired"]
    assert len(body["extras"]["signals_sent"]) == 11  # auto-signals to CoopBank
    p = c.get(f"/api/investigations/{aid}/proof/1").json()
    assert p["root"] == body["result"]["manifest"]["evidence_merkle_root"] and p["proof"]


def test_hold_flow_with_counterparty_ack(client):
    c, led, w = client
    aid = w.meta["story"]["alerts"]["step1"]
    c.post("/api/investigations", json={"alert_id": aid, "use_model": False})
    r = c.post("/api/decisions/hold", json={"alert_id": aid, "analyst": "priya"}).json()
    assert len(r["requested"]) == 11 and len(r["internal"]) == 1
    inbox = c.get("/api/holds/incoming", params={"bank": "CoopBank"}).json()
    assert len(inbox) == 11 and all(h["account"] in w.meta["story"]["mules"] for h in inbox)
    assert all(h["holdable_paise"] <= h["amount_paise"] for h in inbox)
    hid = inbox[0]["hold_id"]
    assert c.post("/api/holds/ack", json={"hold_id": hid, "bank": "BankB"}).status_code == 403
    ack = c.post("/api/holds/ack", json={"hold_id": hid, "bank": "CoopBank"}).json()["hold"]
    assert ack["state"] == "ACKED"
    assert 0 < ack["held_amount_paise"] <= inbox[0]["amount_paise"]
    assert ack["held_amount_paise"] == inbox[0]["holdable_paise"]
    assert c.post("/api/holds/reject", json={"hold_id": inbox[1]["hold_id"], "bank": "CoopBank"}).status_code == 400
    case = c.get(f"/api/ledger/cases/{r['case_id']}").json()
    assert case["case"]["case"]["state"] == "HOLDS_ACTIVE"
    assert case["alert_id"] == aid
    assert set(case["accounts"].values()) <= set(w.meta["story"]["mules"]) | {None}
    assert [e[0] for e in case["history"]] == ["CaseOpened", "EvidenceAnchored"]


def test_hold_refused_when_not_recommended(client):
    c, _, w = client
    fp = next(a for a in w.alerts if a["rule_id"] == "R-FANOUT-01" and not a["label"]["typologies"])
    c.post("/api/investigations", json={"alert_id": fp["alert_id"], "use_model": False})
    assert c.post("/api/decisions/hold", json={"alert_id": fp["alert_id"]}).status_code == 409
    assert c.post("/api/decisions/dismiss", json={"alert_id": fp["alert_id"]}).json()["dismissed"]


def test_ledger_down_gives_503(small_world):
    c = TestClient(create_app(small_world.dir, llm=LLM([]), ledger=None))
    aid = small_world.meta["story"]["alerts"]["step1"]
    c.post("/api/investigations", json={"alert_id": aid, "use_model": False})
    assert c.post("/api/decisions/hold", json={"alert_id": aid}).status_code == 503
    assert c.get("/api/config").json()["ledger"] is False
