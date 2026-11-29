"""Ledger contracts (mirror of ledger/shared/src/contracts.ts).

Only hashes, pseudonymous fingerprints and state transitions go on-chain. Signals are
private data (implicit org collection of the target bank) and carry a random nonce so
the on-chain private-data hash cannot be brute-forced.
"""

from __future__ import annotations

import json
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from .common import (
    BankId,
    Frozen,
    HoldId,
    LedgerCaseId,
    Paise,
    ScoreBand,
    Sha256Hex,
    Typology,
    UtcDatetime,
)

STATE_MACHINE_PATH = Path(__file__).resolve().parents[2] / "contracts" / "state_machine.json"

MspId = str  # e.g. "BankAMSP", "RegulatorMSP", "LEAMSP"
Actor = str  # "analyst:<cert-id>" | "system:<MSP>" | "keeper"


class CaseState(StrEnum):
    OPENED = "OPENED"
    EVIDENCE_ANCHORED = "EVIDENCE_ANCHORED"
    HOLDS_ACTIVE = "HOLDS_ACTIVE"
    ESCALATED = "ESCALATED"
    CLOSED = "CLOSED"


class HoldState(StrEnum):
    REQUESTED = "REQUESTED"
    ACKED = "ACKED"
    REJECTED = "REJECTED"
    DEADLINE_MISSED = "DEADLINE_MISSED"
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"


class LedgerCase(Frozen):
    case_id: LedgerCaseId
    opened_by: MspId
    alert_ref_hash: Sha256Hex  # sha256 of the internal alert id + salt; never the id itself
    state: CaseState
    created_at: UtcDatetime
    updated_at: UtcDatetime
    hold_ids: list[HoldId] = Field(default_factory=list)


class EvidenceAnchor(Frozen):
    case_id: LedgerCaseId
    merkle_root: Sha256Hex
    manifest_hash: Sha256Hex
    leaf_count: int = Field(ge=1)
    anchored_by: MspId
    actor: Actor
    ts: UtcDatetime


class Signal(Frozen):
    """Private data record. Directed (target_msp set) or pool (target_msp None, cut for D0-D5)."""

    signal_id: str = Field(pattern=r"^S-[0-9a-f]{12}$")
    fingerprint: Sha256Hex  # HMAC-SHA256(epoch key, normalized identifier)
    epoch: str = Field(pattern=r"^\d{4}-\d{2}$")
    typology: Typology
    score_band: ScoreBand
    source_msp: MspId
    target_msp: MspId | None
    actor: Actor  # "system:<MSP>" for auto-signals
    nonce: str = Field(pattern=r"^[0-9a-f]{32}$")  # salt against private-data-hash brute force
    ts: UtcDatetime


class HoldRequest(Frozen):
    hold_id: HoldId
    case_id: LedgerCaseId
    requesting_msp: MspId
    holding_msp: MspId
    account_fingerprint: Sha256Hex
    amount_paise: Paise  # requested (traced) amount
    held_amount_paise: Paise | None = None  # actually held on acknowledgement (<= requested)
    expiry_at: UtcDatetime
    ack_deadline_at: UtcDatetime
    state: HoldState
    reason: str | None = Field(default=None, max_length=300)
    release_approvals: list[MspId] = Field(default_factory=list)


class LedgerEventType(StrEnum):
    CASE_OPENED = "CaseOpened"
    EVIDENCE_ANCHORED = "EvidenceAnchored"
    SIGNAL_SHARED = "SignalShared"
    SIGNAL_LOOKED_UP = "SignalLookedUp"
    HOLD_REQUESTED = "HoldRequested"
    HOLD_ACKED = "HoldAcked"
    HOLD_REJECTED = "HoldRejected"
    HOLD_RELEASE_APPROVED = "HoldReleaseApproved"
    HOLD_RELEASED = "HoldReleased"
    HOLD_EXPIRED = "HoldExpired"
    HOLD_DEADLINE_MISSED = "HoldDeadlineMissed"
    CASE_ESCALATED = "CaseEscalated"
    CASE_CLOSED = "CaseClosed"


class LedgerEvent(Frozen):
    """One per transition. Gateway pushes these to the UI over WebSocket /events."""

    event_id: str
    type: LedgerEventType
    tx_id: str
    msp: MspId
    actor: Actor
    ts: UtcDatetime
    case_id: LedgerCaseId | None = None
    hold_id: HoldId | None = None
    payload: dict[str, Any] = Field(default_factory=dict)  # never PII


# ---------------------------------------------------------------- state machine


class Transition(Frozen):
    from_: str = Field(alias="from")
    to: str
    fn: str
    by: Literal["opener", "requester", "holder", "both", "any_bank", "keeper"]


@lru_cache(maxsize=1)
def load_state_machine() -> dict[str, Any]:
    return json.loads(STATE_MACHINE_PATH.read_text(encoding="utf-8"))


def transitions(machine: Literal["case", "hold"]) -> list[Transition]:
    return [Transition.model_validate(t) for t in load_state_machine()[machine]["transitions"]]


def find_transition(machine: Literal["case", "hold"], from_state: str, fn: str) -> Transition | None:
    for t in transitions(machine):
        if t.from_ == from_state and t.fn == fn:
            return t
    return None


ORG_MSPS: dict[str, MspId] = {b.value: f"{b.value}MSP" for b in BankId} | {
    "Regulator": "RegulatorMSP",
    "LEA": "LEAMSP",
}
