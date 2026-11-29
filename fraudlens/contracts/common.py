"""Shared primitives. Frozen on D0; change only by team agreement (see docs/contracts.md)."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

CONTRACTS_VERSION = "0.2.0"


class Frozen(BaseModel):
    """Base for every contract model: unknown fields rejected, instances immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True)


# --- Money: always integer paise. Never floats for amounts. ₹1 = 100 paise. ---
Paise = Annotated[int, Field(ge=0, description="Amount in paise (integer). ₹1 = 100.")]


def _require_utc(v: datetime) -> datetime:
    if v.tzinfo is None or v.utcoffset() != timezone.utc.utcoffset(None):
        raise ValueError("timestamps must be timezone-aware UTC")
    return v


UtcDatetime = Annotated[datetime, AfterValidator(_require_utc)]

# --- Identifiers (masked tokens; real identifiers never reach prompts or the ledger) ---
AccountToken = Annotated[str, Field(pattern=r"^ACC_\d{4,6}$")]
CustomerToken = Annotated[str, Field(pattern=r"^CUST_\d{4,6}$")]
DeviceToken = Annotated[str, Field(pattern=r"^DEV_\d{4,6}$")]
VpaToken = Annotated[str, Field(pattern=r"^VPA_\d{4,6}$")]
AlertId = Annotated[str, Field(pattern=r"^ALERT-\d{4,6}$")]
CaseId = Annotated[str, Field(pattern=r"^C-\d{4,6}$")]
LedgerCaseId = Annotated[str, Field(pattern=r"^LC-[0-9a-f]{12}$")]
HoldId = Annotated[str, Field(pattern=r"^H-[0-9a-f]{12}$")]
PlaybookId = Annotated[str, Field(pattern=r"^PB-[A-Z_]+-\d{2}$")]
CallId = Annotated[str, Field(pattern=r"^t\d+$")]
ClaimId = Annotated[str, Field(pattern=r"^c\d+$")]
Sha256Hex = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class BankId(StrEnum):
    BANK_A = "BankA"  # victim's bank
    BANK_B = "BankB"  # first receiving bank
    COOP = "CoopBank"  # cooperative bank holding the mule layer
    BANK_C = "BankC"  # background bank
    BANK_D = "BankD"  # background bank


def msp_of(bank: BankId) -> str:
    """Fabric MSP ID for a bank, e.g. BankA -> BankAMSP."""
    return f"{bank.value}MSP"


class Typology(StrEnum):
    FANOUT = "FANOUT"
    DORMANT_INFLOW = "DORMANT_INFLOW"
    RAPID_PASS_THROUGH = "RAPID_PASS_THROUGH"
    CIRCULAR_FLOW = "CIRCULAR_FLOW"
    STRUCTURING = "STRUCTURING"
    MULE_RING_SHARED_DEVICE = "MULE_RING_SHARED_DEVICE"


class Channel(StrEnum):
    UPI = "UPI"
    IMPS = "IMPS"
    NEFT = "NEFT"
    RTGS = "RTGS"
    CARD = "CARD"
    CASH = "CASH"


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class ScoreBand(StrEnum):
    """Coarse band shared cross-bank instead of the raw score."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


def risk_level_for(score: float) -> RiskLevel:
    """Code-owned mapping from risk score (0..1) to level. The LLM never sets this."""
    if not 0.0 <= score <= 1.0:
        raise ValueError("score must be in [0, 1]")
    if score >= 0.85:
        return RiskLevel.CRITICAL
    if score >= 0.70:
        return RiskLevel.HIGH
    if score >= 0.40:
        return RiskLevel.MEDIUM
    return RiskLevel.LOW


def score_band_for(score: float) -> ScoreBand:
    level = risk_level_for(score)
    if level in (RiskLevel.HIGH, RiskLevel.CRITICAL):
        return ScoreBand.HIGH
    return ScoreBand.MEDIUM if level is RiskLevel.MEDIUM else ScoreBand.LOW
