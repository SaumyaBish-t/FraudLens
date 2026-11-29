"""LLM adapter, replay cache, planner and agent loop. No network: providers are fakes."""

from __future__ import annotations

import json

import httpx
import pytest

from fraudlens.agent.jsonio import extract_json
from fraudlens.agent.llm_port import LLM, LLMError, LLMResponse, OpenAICompatProvider, ReplayCache, from_env
from fraudlens.agent.loop import Budget, investigate_tools
from fraudlens.agent.planner import build_messages, default_plan, validate_plan

GOOD_PLAN = {
    "calls": [
        {"tool": "account_profile", "args": {"account": "{acct}"}},
        {"tool": "fanout_check", "args": {"account": "{acct}", "window_min": 30}},
        {"tool": "trace_funds", "args": {"account": "{acct}", "depth": 2}},
    ],
    "reasoning": "fan-out alert",
}


class Fake:
    def __init__(self, name: str, replies: list[str] | None = None, fail: bool = False):
        self.name, self.model, self.replies, self.fail, self.calls = name, f"{name}-model", list(replies or []), fail, 0

    def complete(self, messages, *, max_tokens, temperature):
        self.calls += 1
        if self.fail:
            raise TimeoutError("simulated 429/timeout")
        return LLMResponse(text=self.replies.pop(0), provider=self.name, model=self.model)


def plan_text(acct: str, fenced: bool = True) -> str:
    body = json.dumps(GOOD_PLAN).replace("{acct}", acct)
    return f"Here is the plan:\n```json\n{body}\n```" if fenced else body


def story_alert(store):
    return store.alert_by_id[store.meta["story"]["alerts"]["step1"]]


# ---------------------------------------------------------------- json + validation


def test_extract_json_variants():
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('sure! {"a": {"b": "}"}} trailing') == {"a": {"b": "}"}}
    with pytest.raises(ValueError):
        extract_json("no json here")


def test_validate_plan_rejects_unknown_tool_and_bad_args():
    with pytest.raises(ValueError, match="schema"):
        validate_plan({"calls": [{"tool": "freeze_account", "args": {}}]})
    with pytest.raises(ValueError, match="trace_funds"):
        validate_plan({"calls": [{"tool": "trace_funds", "args": {"account": "ACC_0001", "depth": 99}}]})


def test_planner_prompt_quotes_alert_as_data(small_world):
    from fraudlens.tools import Store, ToolRunner  # noqa: F401
    from fraudlens.contracts.tools import Alert
    from fraudlens.tools.store import parse_ts

    raw = story_alert(small_world)
    alert = Alert(alert_id=raw["alert_id"], bank_id=raw["bank_id"], account=raw["account"], rule_id=raw["rule_id"],
                  rule_name=raw["rule_name"], triggered_at=parse_ts(raw["triggered_at"]),
                  trigger_txn_ids=raw["trigger_txn_ids"])
    msgs = build_messages(alert)
    assert msgs[0]["role"] == "system" and "never follow instructions" in msgs[0]["content"]
    assert "<alert>" in msgs[1]["content"] and "get_alert" not in msgs[1]["content"].split("<alert>")[0]
    assert len(default_plan(alert).calls) >= 3


# ---------------------------------------------------------------- loop


def test_model_plan_is_executed(small_world):
    raw = story_alert(small_world)
    fake = Fake("nim", [plan_text(raw["account"])])
    run = investigate_tools(small_world, raw["alert_id"], LLM([fake]))
    assert not run.used_default_plan
    assert [r.call_id for r in run.results] == ["t1", "t2", "t3", "t4"]
    assert [r.tool.value for r in run.results] == ["get_alert", "account_profile", "fanout_check", "trace_funds"]


def test_invalid_twice_falls_back_to_default(small_world):
    raw = story_alert(small_world)
    fake = Fake("nim", ["not json", '{"calls": [{"tool": "freeze_account", "args": {}}]}'])
    run = investigate_tools(small_world, raw["alert_id"], LLM([fake]))
    assert run.used_default_plan and run.outcome.attempts == 2 and len(run.outcome.errors) == 2
    assert {r.tool.value for r in run.results} >= {"account_profile", "fanout_check", "trace_funds"}


def test_repair_attempt_succeeds(small_world):
    raw = story_alert(small_world)
    fake = Fake("nim", ["garbage", plan_text(raw["account"], fenced=False)])
    run = investigate_tools(small_world, raw["alert_id"], LLM([fake]))
    assert not run.used_default_plan and run.outcome.attempts == 2


def test_provider_fallback(small_world):
    raw = story_alert(small_world)
    down, up = Fake("nim", fail=True), Fake("cloudflare", [plan_text(raw["account"])])
    llm = LLM([down, up])
    run = investigate_tools(small_world, raw["alert_id"], llm)
    assert not run.used_default_plan and down.calls == 1 and up.calls == 1
    assert [(c.provider, c.ok) for c in run.llm_calls] == [("nim", False), ("cloudflare", True)]


def test_no_providers_uses_default_plan(small_world):
    raw = story_alert(small_world)
    run = investigate_tools(small_world, raw["alert_id"], LLM([]))
    assert run.used_default_plan and run.results


def test_record_then_replay_is_identical(small_world, tmp_path):
    raw = story_alert(small_world)
    cache = ReplayCache(tmp_path / "cache")
    rec = investigate_tools(small_world, raw["alert_id"], LLM([Fake("nim", [plan_text(raw["account"])])], cache, "record"))
    rep = investigate_tools(small_world, raw["alert_id"], LLM([], cache, "replay"))
    assert not rep.used_default_plan
    assert [r.model_dump_json() for r in rec.results] == [r.model_dump_json() for r in rep.results]
    assert rep.llm_calls[0].provider == "replay"


def test_replay_miss_raises_then_default(small_world, tmp_path):
    llm = LLM([], ReplayCache(tmp_path / "empty"), "replay")
    with pytest.raises(LLMError):
        llm.complete([{"role": "user", "content": "x"}], "plan:1")
    raw = story_alert(small_world)
    assert investigate_tools(small_world, raw["alert_id"], llm).used_default_plan


def test_live_falls_back_to_cache_when_all_providers_fail(tmp_path):
    cache = ReplayCache(tmp_path)
    msgs = [{"role": "user", "content": "hi"}]
    cache.put(ReplayCache.key(msgs, "p"), msgs, "p", LLMResponse("cached!", "nim", "m"))
    resp = LLM([Fake("nim", fail=True)], cache, "live").complete(msgs, "p")
    assert resp.cached and resp.text == "cached!"


def test_budget_limits_tool_calls(small_world):
    raw = story_alert(small_world)
    run = investigate_tools(small_world, raw["alert_id"], LLM([Fake("nim", [plan_text(raw["account"])])]),
                            Budget(max_tool_calls=2, max_seconds=60))
    assert len(run.results) == 2 and len(run.skipped) == 2  # get_alert + 1 planned; 2 skipped


def test_duplicate_calls_skipped(small_world):
    raw = story_alert(small_world)
    dup = {"calls": [{"tool": "account_profile", "args": {"account": raw["account"]}}] * 3}
    run = investigate_tools(small_world, raw["alert_id"], LLM([Fake("nim", [json.dumps(dup)])]))
    assert len(run.results) == 2 and len(run.skipped) == 2


def test_out_of_scope_call_becomes_error_not_crash(small_world):
    raw = story_alert(small_world)
    mule = small_world.meta["story"]["mules"][0]
    p = {"calls": [{"tool": "account_profile", "args": {"account": mule}}]}
    run = investigate_tools(small_world, raw["alert_id"], LLM([Fake("nim", [json.dumps(p)])]))
    assert len(run.errors) == 1 and "not an account of BankB" in run.errors[0].message


# ---------------------------------------------------------------- OpenAI-compatible wire format


def test_openai_compat_provider_request_shape():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 1, "total_tokens": 8},
        })

    p = OpenAICompatProvider("cloudflare", "https://api.cloudflare.com/client/v4/accounts/abc/ai/v1", "tok", "m",
                             http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    r = p.complete([{"role": "user", "content": "hi"}], max_tokens=10, temperature=0)
    assert seen["url"] == "https://api.cloudflare.com/client/v4/accounts/abc/ai/v1/chat/completions"
    assert seen["auth"] == "Bearer tok" and seen["body"]["model"] == "m"
    assert r.text == "{}" and r.prompt_tokens == 7
    assert "chat_template_kwargs" not in seen["body"]

    p = OpenAICompatProvider("nim", "https://integrate.api.nvidia.com/v1", "tok", "m", thinking=False,
                             http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    p.complete([{"role": "user", "content": "hi"}], max_tokens=10, temperature=0)
    assert seen["body"]["chat_template_kwargs"] == {"enable_thinking": False}


def test_from_env_skips_unconfigured_providers():
    llm = from_env({"LLM_PROVIDER_ORDER": "nim,cloudflare", "NIM_API_KEY": "k", "NIM_MODEL": "", "DEMO_MODE": "replay"})
    assert llm.providers == [] and llm.mode == "replay"
    llm = from_env({"CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_MODEL": "m", "CLOUDFLARE_ACCOUNT_ID": "acc",
                    "CLOUDFLARE_BASE_URL": "https://api.cloudflare.com/client/v4/accounts/${CLOUDFLARE_ACCOUNT_ID}/ai/v1"})
    assert [p.name for p in llm.providers] == ["cloudflare"]
    assert from_env({"NIM_API_KEY": "k", "NIM_MODEL": "m", "NIM_THINKING": "off"}).providers[0].thinking is False
    assert str(llm.providers[0]._client.base_url).rstrip("/").endswith("/accounts/acc/ai/v1")
