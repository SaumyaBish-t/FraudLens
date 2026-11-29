"""Offline demo: a recorded run must replay identically with no provider and a fresh ledger."""

from __future__ import annotations

import json

from fraudlens.agent.investigate import investigate
from fraudlens.agent.llm_port import LLM, LLMResponse, ReplayCache
from fraudlens.contracts.common import BankId
from fraudlens.ledger_client import MemorySignalLedger, account_fingerprint


class Scripted:
    """Answers the planner with garbage (-> default plan) and the narrator with one numeric claim."""

    name, model = "nim", "scripted"

    def __init__(self):
        self.calls = 0

    def complete(self, messages, *, max_tokens, temperature):
        self.calls += 1
        user = messages[1]["content"]
        if user.startswith("TOOLS:"):
            return LLMResponse(text="no plan", provider="nim", model="scripted")
        out = json.loads(user.split("TOOL OUTPUTS:\n", 1)[1].split("\n\nCODE FINDINGS", 1)[0])
        prof = next(r["call_id"] for r in out if r["tool"] == "account_profile")
        claim = {"id": "c1", "kind": "numeric", "text": "Opened {{%s.age_days}} days ago" % prof, "refs": [prof]}
        return LLMResponse(text=json.dumps({"claims": [claim]}), provider="nim", model="scripted")


def _demo(store, llm, ledger):
    ids = store.meta["story"]["alerts"]
    return [investigate(store, ids[k], llm, ledger=ledger, auto_signal="threshold") for k in ("step1", "mule_layer")]


def test_recorded_demo_replays_offline(small_world, tmp_path):
    cache = ReplayCache(tmp_path / "cache")
    live = Scripted()
    rec = _demo(small_world, LLM([live], cache, "record"), MemorySignalLedger())
    assert all(b.narrator_source == "model" for b in rec)
    rep = _demo(small_world, LLM([], cache, "replay"), MemorySignalLedger())
    assert [b.narrator_source for b in rep] == ["model", "model"]
    assert [[c.rendered_text for c in b.result.claims] for b in rep] == [[c.rendered_text for c in b.result.claims] for b in rec]
    # the Co-op investigation saw Bank B's signal in both runs, so its prompt (and cache key) matched
    assert rep[1].risk.signal_bonus > 0


def test_replay_ignores_repeated_signals(small_world, tmp_path):
    cache = ReplayCache(tmp_path / "cache")
    _demo(small_world, LLM([Scripted()], cache, "record"), MemorySignalLedger())
    led = MemorySignalLedger()
    ids = small_world.meta["story"]["alerts"]
    for _ in range(3):  # presenter re-runs Bank B three times: three identical signals
        investigate(small_world, ids["step1"], LLM([], cache, "replay"), ledger=led, auto_signal="threshold")
    b = investigate(small_world, ids["mule_layer"], LLM([], cache, "replay"), ledger=led, auto_signal="threshold")
    assert b.narrator_source == "model"


def test_record_mode_reuses_cache(small_world, tmp_path):
    cache = ReplayCache(tmp_path / "cache")
    p = Scripted()
    llm = LLM([p], cache, "record")
    ids = small_world.meta["story"]["alerts"]
    investigate(small_world, ids["step1"], llm, ledger=MemorySignalLedger())
    first = p.calls
    investigate(small_world, ids["step1"], llm, ledger=MemorySignalLedger())
    assert first > 0 and p.calls == first, "second identical run must come from the cache"


def test_memory_ledger_visibility(small_world):
    led = MemorySignalLedger()
    fp = account_fingerprint(small_world, small_world.meta["story"]["mules"][0])
    led.share_signal(BankId.BANK_B, "system:BankBMSP", BankId.COOP, fp, "FANOUT", "high")
    assert len(led.lookup_signal(BankId.COOP, "x", fp)["signals"]) == 1
    assert led.lookup_signal(BankId.BANK_A, "x", fp)["signals"] == []
