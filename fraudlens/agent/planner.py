"""Planner step: alert -> PlannerOutput (validated), with one repair attempt and a
deterministic default plan when the model is unavailable or keeps returning bad plans."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from fraudlens.agent.jsonio import extract_json
from fraudlens.agent.llm_port import LLM, LLMError, Message
from fraudlens.contracts.claims import PlannerOutput
from fraudlens.contracts.crypto import sha256_hex
from fraudlens.contracts.tools import Alert, ToolCall, ToolName
from fraudlens.tools.base import REGISTRY, tool_catalog

PROMPT_DIR = Path(__file__).parent / "prompts"
SYSTEM_PROMPT = (PROMPT_DIR / "planner_system.md").read_text(encoding="utf-8")
PROMPT_HASH = sha256_hex(SYSTEM_PROMPT.encode("utf-8"))
MAX_ATTEMPTS = 2


def default_plan(alert: Alert) -> PlannerOutput:
    """Deterministic tool sequence per alert rule. Used when the model fails twice."""
    acct = alert.account
    first_txn = alert.trigger_txn_ids[0] if alert.trigger_txn_ids else None
    calls = [ToolCall(tool=ToolName.ACCOUNT_PROFILE, args={"account": acct})]
    rule = alert.rule_id
    if rule.startswith("R-FANOUT") or rule.startswith("R-SHARED_DEVICE"):
        calls += [ToolCall(tool=ToolName.FANOUT_CHECK, args={"account": acct, "window_min": 30}),
                  ToolCall(tool=ToolName.DORMANT_INFLOW_CHECK, args={"account": acct}),
                  ToolCall(tool=ToolName.TRACE_FUNDS, args={"account": acct, "depth": 3, "window_min": 60})]
    elif rule.startswith("R-DORMANT_INFLOW"):
        calls += [ToolCall(tool=ToolName.DORMANT_INFLOW_CHECK, args={"account": acct}),
                  ToolCall(tool=ToolName.FANOUT_CHECK, args={"account": acct, "window_min": 60}),
                  ToolCall(tool=ToolName.TRACE_FUNDS, args={"account": acct, "depth": 3, "window_min": 120})]
    elif rule.startswith("R-LARGE_OUTFLOW"):
        args = {"account": acct, "depth": 2, "window_min": 30} | ({"from_txn_id": first_txn} if first_txn else {})
        calls += [ToolCall(tool=ToolName.TRACE_FUNDS, args=args)]
    else:  # pass-through, circular, structuring and anything new
        calls += [ToolCall(tool=ToolName.DORMANT_INFLOW_CHECK, args={"account": acct}),
                  ToolCall(tool=ToolName.FANOUT_CHECK, args={"account": acct, "window_min": 120}),
                  ToolCall(tool=ToolName.TRACE_FUNDS, args={"account": acct, "depth": 3, "window_min": 240})]
    return PlannerOutput(calls=calls, reasoning=f"default plan for {rule}")


def build_messages(alert: Alert) -> list[Message]:
    tools = [t for t in tool_catalog() if t["tool"] != ToolName.GET_ALERT.value]
    user = (
        "TOOLS:\n" + json.dumps(tools, separators=(",", ":"))
        + "\n\n<alert>\n" + alert.model_dump_json() + "\n</alert>\n\nReturn the JSON plan."
    )
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]


def validate_plan(raw: object) -> PlannerOutput:
    """Schema + tool existence + per-tool args validation. Raises ValueError with a readable message."""
    try:
        plan = PlannerOutput.model_validate(raw)
    except ValidationError as e:
        raise ValueError(f"plan does not match schema: {e.errors(include_url=False)[:3]}") from e
    problems = []
    for i, c in enumerate(plan.calls):
        spec = REGISTRY.get(c.tool)
        if spec is None:
            problems.append(f"call {i}: tool {c.tool.value} is not available")
            continue
        try:
            spec.args_model.model_validate(c.args)
        except ValidationError as e:
            problems.append(f"call {i} ({c.tool.value}): {e.errors(include_url=False)[:2]}")
    if problems:
        raise ValueError("; ".join(problems))
    return plan


@dataclass
class PlanOutcome:
    plan: PlannerOutput
    used_default: bool
    attempts: int
    errors: list[str] = field(default_factory=list)


def plan(llm: LLM, alert: Alert) -> PlanOutcome:
    messages = build_messages(alert)
    errors: list[str] = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            resp = llm.complete(messages, purpose=f"plan:{attempt}")
        except LLMError as e:
            errors.append(str(e))
            return PlanOutcome(default_plan(alert), True, attempt, errors)
        try:
            return PlanOutcome(validate_plan(extract_json(resp.text)), False, attempt, errors)
        except ValueError as e:
            errors.append(str(e))
            messages = messages + [
                {"role": "assistant", "content": resp.text[:2000]},
                {"role": "user", "content": f"That plan was invalid: {e}. Reply with a corrected JSON plan only."},
            ]
    return PlanOutcome(default_plan(alert), True, MAX_ATTEMPTS, errors)
