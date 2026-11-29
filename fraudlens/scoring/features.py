"""Alert feature vector shared by similar-case retrieval, risk scoring and the case generator.

Raw features are computed by code from bank-scoped tools; ``vector`` normalises them to [0, 1].
"""

from __future__ import annotations

import math
from typing import TypedDict

FEATURES = [
    "fanout_recipients",
    "inflow_ratio",
    "days_dormant",
    "account_age_days",
    "shared_accounts",
    "near_threshold",
    "traced_share",
    "is_business",
]


class RawFeatures(TypedDict):
    fanout_recipients: int
    inflow_ratio: float
    days_dormant: int
    account_age_days: int
    shared_accounts: int
    near_threshold: int
    traced_share: float
    is_business: int


def vector(raw: RawFeatures | dict) -> list[float]:
    return [
        min(raw["fanout_recipients"], 20) / 20,
        min(math.log10(1 + max(raw["inflow_ratio"], 0)) / 8, 1.0),
        min(raw["days_dormant"], 180) / 180,
        min(raw["account_age_days"], 730) / 730,
        min(raw["shared_accounts"], 6) / 6,
        min(raw["near_threshold"], 12) / 12,
        max(0.0, min(raw["traced_share"], 1.0)),
        float(bool(raw["is_business"])),
    ]


def similarity(a: list[float], b: list[float]) -> float:
    """1 - normalised Euclidean distance, in [0, 1]."""
    d = math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))
    return max(0.0, 1.0 - d / math.sqrt(len(a)))
