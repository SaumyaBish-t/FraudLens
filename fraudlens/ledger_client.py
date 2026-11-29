"""Client for the ledger gateway (mock engine or Fabric, same REST API) + identifier fingerprints.

Real identifiers (IFSC + account number) never leave this process: only HMAC fingerprints go
to the ledger. The consortium key comes from ``SIGNAL_HMAC_KEY_HEX``; without it a fixed
demo key is used and ``key_is_demo`` is True (fine for the hackathon, never for production).
"""

from __future__ import annotations

import hashlib
import os
import secrets
from dataclasses import dataclass, field
from typing import Any

import httpx

from fraudlens.contracts.common import msp_of, BankId
from fraudlens.contracts.crypto import fingerprint

DEMO_KEY = hashlib.sha256(b"fraudlens-demo-consortium-key-2026-12").digest()


def consortium_key() -> tuple[bytes, bool]:
    hexkey = os.environ.get("SIGNAL_HMAC_KEY_HEX", "").strip()
    if hexkey:
        key = bytes.fromhex(hexkey)
        if len(key) < 32:
            raise ValueError("SIGNAL_HMAC_KEY_HEX must be at least 32 bytes")
        return key, False
    return DEMO_KEY, True


def epoch() -> str:
    return os.environ.get("SIGNAL_EPOCH", "2026-12")


def account_fingerprint(store, account: str) -> str:
    acc = store.accounts[account]
    key, _ = consortium_key()
    return fingerprint(key, "account", acc.account_no, acc.ifsc)


class LedgerUnavailable(RuntimeError):
    pass


class LedgerRejected(RuntimeError):
    def __init__(self, status: int, body: dict[str, Any]):
        super().__init__(f"{status} {body.get('error')}: {body.get('message')}")
        self.status = status
        self.body = body


@dataclass
class LedgerClient:
    base_url: str = field(default_factory=lambda: os.environ.get("LEDGER_GATEWAY_URL", "http://127.0.0.1:7070"))
    # Fabric submits wait for commit (~0.5-2 s each, serialised in the gateway); the mock answers in ms
    timeout_s: float = field(default_factory=lambda: float(os.environ.get("LEDGER_TIMEOUT_S", "20")))
    transport: httpx.BaseTransport | None = None  # tests inject a mock transport

    def __post_init__(self) -> None:
        # Windows resolves "localhost" to ::1 first; the gateway listens on 127.0.0.1, so every call
        # would wait for the IPv6 attempt to fail. Use the IPv4 loopback directly.
        self.base_url = self.base_url.replace("://localhost", "://127.0.0.1").rstrip("/")

    def _client(self) -> httpx.Client:
        return httpx.Client(base_url=self.base_url, timeout=self.timeout_s, transport=self.transport)

    def _call(self, method: str, path: str, bank: BankId | str, actor: str, body: dict | None = None,
              mock_now: str | None = None) -> Any:
        msp = msp_of(BankId(bank)) if not str(bank).endswith("MSP") else str(bank)
        headers = {"X-Org-Msp": msp, "X-Actor": actor}
        if mock_now:
            headers["X-Mock-Now"] = mock_now
        try:
            with self._client() as c:
                r = c.request(method, path, json=body, headers=headers)
        except httpx.HTTPError as e:
            raise LedgerUnavailable(f"ledger gateway unreachable at {self.base_url}: {e}") from e
        data = r.json()
        if r.status_code >= 400:
            raise LedgerRejected(r.status_code, data)
        return data

    def health(self) -> bool:
        try:
            with self._client() as c:
                return c.get("/health").status_code == 200
        except httpx.HTTPError:
            return False

    # --- signals
    def share_signal(self, bank, actor, target_bank, fp: str, typology: str, score_band: str) -> dict:
        return self._call("POST", "/signals", bank, actor, {
            "target_msp": msp_of(BankId(target_bank)), "fingerprint": fp, "epoch": epoch(), "typology": typology,
            "score_band": score_band, "nonce": secrets.token_hex(16)})

    def lookup_signal(self, bank, actor, fp: str) -> dict:
        return self._call("GET", f"/signals/{fp}", bank, actor)

    # --- cases and holds
    def open_case(self, bank, actor, alert_ref_hash: str) -> dict:
        return self._call("POST", "/cases", bank, actor, {"alert_ref_hash": alert_ref_hash})

    def anchor(self, bank, actor, case_id: str, merkle_root: str, manifest_hash: str, leaf_count: int) -> dict:
        return self._call("POST", f"/cases/{case_id}/evidence", bank, actor,
                          {"merkle_root": merkle_root, "manifest_hash": manifest_hash, "leaf_count": leaf_count})

    def request_hold(self, bank, actor, case_id: str, holding_bank, account_fp: str, amount_paise: int,
                     expiry_at: str, ack_deadline_at: str) -> dict:
        return self._call("POST", "/holds", bank, actor, {
            "case_id": case_id, "holding_msp": msp_of(BankId(holding_bank)), "account_fingerprint": account_fp,
            "amount_paise": amount_paise, "expiry_at": expiry_at, "ack_deadline_at": ack_deadline_at})

    def hold_action(self, bank, actor, hold_id: str, action: str, body: dict | None = None) -> dict:
        assert action in ("ack", "reject", "release")
        return self._call("POST", f"/holds/{hold_id}/{action}", bank, actor, body or {})

    def escalate(self, bank, actor, case_id: str, reason: str) -> dict:
        return self._call("POST", f"/cases/{case_id}/escalate", bank, actor, {"reason": reason})

    def close(self, bank, actor, case_id: str) -> dict:
        return self._call("POST", f"/cases/{case_id}/close", bank, actor)

    def list_holds(self, bank) -> list:
        msp = msp_of(BankId(bank)) if not str(bank).endswith("MSP") else str(bank)
        return self._call("GET", f"/holds?msp={msp}", "RegulatorMSP", "analyst:reader")

    def get_case(self, case_id: str) -> dict:
        return self._call("GET", f"/cases/{case_id}", "RegulatorMSP", "analyst:reader")

    def history(self, case_id: str) -> list:
        return self._call("GET", f"/cases/{case_id}/history", "RegulatorMSP", "analyst:reader")


class MemorySignalLedger:
    """In-process stand-in for the gateway's signal routes (share + lookup only).

    Used by ``fraudlens record-demo`` so the demo cache can be recorded without the Node gateway.
    Same visibility rule as the real ledger: a signal is readable only by its target bank.
    """

    base_url = "memory://"

    def __init__(self) -> None:
        self._rows: list[dict[str, Any]] = []

    def health(self) -> bool:
        return True

    def share_signal(self, bank, actor, target_bank, fp: str, typology: str, score_band: str) -> dict:
        sid = f"S-{len(self._rows) + 1:012x}"
        self._rows.append({"signal_id": sid, "fingerprint": fp, "epoch": epoch(), "typology": typology,
                           "score_band": score_band, "source_msp": msp_of(BankId(bank)),
                           "target_msp": msp_of(BankId(target_bank)), "actor": actor, "ts": "2026-12-01T10:05:00Z"})
        return {"signal_id": sid}

    def lookup_signal(self, bank, actor, fp: str) -> dict:
        msp = msp_of(BankId(bank))
        return {"signals": [r for r in self._rows if r["fingerprint"] == fp and r["target_msp"] == msp]}
