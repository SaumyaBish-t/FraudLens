"""D0 contract tests. If these break, a contract changed: update docs/contracts.md and the TS mirror."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from fraudlens.contracts.claims import (
    LITERAL_NUMBER_RE,
    AgentOutput,
    Claim,
    InvestigationResult,
    PlannerOutput,
    strip_placeholders,
)
from fraudlens.contracts.common import RiskLevel, risk_level_for, score_band_for
from fraudlens.contracts.crypto import (
    canonical_json,
    fingerprint,
    merkle_proof,
    merkle_root,
    normalize_identifier,
    to_hashable,
    verify_merkle_proof,
)
from fraudlens.contracts.ledger import (
    CaseState,
    HoldRequest,
    HoldState,
    LedgerCase,
    LedgerEvent,
    Signal,
    find_transition,
    load_state_machine,
)
from fraudlens.contracts.tools import ToolResult

ROOT = Path(__file__).resolve().parents[1]
VECTORS = json.loads((ROOT / "contracts/fixtures/crypto_vectors.json").read_text(encoding="utf-8"))
EXAMPLES = ROOT / "contracts/fixtures/examples"


# ---------------------------------------------------------------- crypto vectors


def test_fingerprint_vectors():
    key = bytes.fromhex(VECTORS["hmac_key_hex"])
    for v in VECTORS["fingerprints"]:
        assert normalize_identifier(v["kind"], v["value"], v.get("ifsc")) == v["normalized"]
        assert fingerprint(key, v["kind"], v["value"], v.get("ifsc")) == v["fingerprint"]


def test_canonical_json_vectors():
    for v in VECTORS["canonical_json"]:
        assert canonical_json(v["input"]).decode("utf-8") == v["output"]


def test_to_hashable_vectors():
    for v in VECTORS["to_hashable"]:
        assert to_hashable(v["input"]) == v["output"]


def test_merkle_vectors_and_tamper():
    for s in VECTORS["merkle"]:
        assert merkle_root(s["items"]) == s["root"]
        for i, item in enumerate(s["items"]):
            assert merkle_proof(s["items"], i) == s["proofs"][i]
            assert verify_merkle_proof(item, s["proofs"][i], s["root"])
        assert not verify_merkle_proof({"tampered": True}, s["proofs"][0], s["root"])


def test_canonical_json_rejects_floats_and_short_keys():
    with pytest.raises(TypeError):
        canonical_json({"a": 1.5})
    with pytest.raises(ValueError):
        fingerprint(b"short", "vpa", "a.b@okbank")


# ---------------------------------------------------------------- examples parse


@pytest.mark.parametrize(
    "name,model",
    [
        ("planner_output", PlannerOutput),
        ("agent_output", AgentOutput),
        ("investigation_result", InvestigationResult),
        ("ledger_case", LedgerCase),
        ("signal", Signal),
        ("hold_request", HoldRequest),
        ("ledger_event", LedgerEvent),
    ],
)
def test_examples_validate(name, model):
    model.model_validate_json((EXAMPLES / f"{name}.json").read_text(encoding="utf-8"))


def test_example_claims_are_strict_clean():
    out = AgentOutput.model_validate_json((EXAMPLES / "agent_output.json").read_text(encoding="utf-8"))
    for c in out.claims:
        assert not LITERAL_NUMBER_RE.search(strip_placeholders(c.text)), c.text


# ---------------------------------------------------------------- claim rules


def test_numeric_claim_needs_placeholder():
    with pytest.raises(ValidationError):
        Claim(id="c1", kind="numeric", text="Sent a lot of money", refs=["t1"])


def test_typology_claim_needs_typology():
    with pytest.raises(ValidationError):
        Claim(id="c1", kind="typology", text="Looks like fan-out", refs=["t1"])


def test_bad_refs_rejected():
    with pytest.raises(ValidationError):
        Claim(id="c1", kind="context", text="x", refs=["case:42"])


def test_tool_result_data_must_match_tool():
    inv = json.loads((EXAMPLES / "investigation_result.json").read_text(encoding="utf-8"))
    fanout = next(tc for tc in inv["tool_calls"] if tc["tool"] == "fanout_check")
    ToolResult.model_validate(fanout)
    with pytest.raises(ValidationError):
        ToolResult.model_validate({**fanout, "tool": "account_profile"})


def test_naive_datetime_rejected():
    inv = json.loads((EXAMPLES / "ledger_case.json").read_text(encoding="utf-8"))
    inv["created_at"] = "2026-12-01T10:00:00"
    with pytest.raises(ValidationError):
        LedgerCase.model_validate(inv)


# ---------------------------------------------------------------- scoring + state machine


def test_risk_mapping():
    assert risk_level_for(0.9) is RiskLevel.CRITICAL
    assert risk_level_for(0.7) is RiskLevel.HIGH
    assert risk_level_for(0.1) is RiskLevel.LOW
    assert score_band_for(0.75).value == "high"


def test_state_machine_states_declared():
    sm = load_state_machine()
    for t in sm["case"]["transitions"]:
        CaseState(t["from"]), CaseState(t["to"])
    for t in sm["hold"]["transitions"]:
        HoldState(t["from"]), HoldState(t["to"])
    assert find_transition("hold", "REQUESTED", "AckHold").by == "holder"
    assert find_transition("hold", "ACKED", "ReleaseHold").by == "both"
    assert find_transition("hold", "RELEASED", "AckHold") is None


def test_scenario_yaml_loads():
    import yaml

    sc = yaml.safe_load((ROOT / "fraudlens/datagen/scenarios/rs5_8cr.yaml").read_text(encoding="utf-8"))
    assert sc["story"]["mule_layer"]["count"] == 11
    assert set(sc["banks"]) == {"BankA", "BankB", "CoopBank", "BankC", "BankD"}
    assert set(sc["injected_typologies"]) == {t.value for t in __import__("fraudlens.contracts.common", fromlist=["Typology"]).Typology}


def test_utc_helper_sanity():
    assert datetime(2026, 12, 1, tzinfo=timezone.utc).utcoffset().total_seconds() == 0
