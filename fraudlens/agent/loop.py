"""Agent loop (D1 scope): get_alert -> plan -> execute tools within budget.

D2 adds the narrative step, the claim renderer and the verifier on top of ``AgentRun``.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

from fraudlens.agent.llm_port import LLM, CallLog
from fraudlens.agent.planner import PlanOutcome, plan
from fraudlens.contracts.common import BankId
from fraudlens.contracts.tools import Alert, ToolCall, ToolName, ToolResult
from fraudlens.tools import Store, ToolCallError, ToolRunner
from fraudlens.tools.store import parse_ts


@dataclass
class Budget:
    max_tool_calls: int = field(default_factory=lambda: int(os.environ.get("AGENT_MAX_TOOL_CALLS", "12")))
    max_seconds: float = field(default_factory=lambda: float(os.environ.get("AGENT_MAX_SECONDS", "60")))


@dataclass
class AgentRun:
    alert: Alert
    outcome: PlanOutcome
    results: list[ToolResult]
    errors: list[ToolCallError]
    llm_calls: list[CallLog]
    skipped: list[ToolCall] = field(default_factory=list)  # dropped by budget or as duplicates
    elapsed_ms: int = 0
    runner: ToolRunner | None = None  # kept so the pipeline can add evidence calls

    @property
    def used_default_plan(self) -> bool:
        return self.outcome.used_default


def investigate_tools(store: Store, alert_id: str, llm: LLM, budget: Budget | None = None,
                      bank_id: str | None = None, ledger=None) -> AgentRun:
    budget = budget or Budget()
    t0 = time.perf_counter()
    n_logged = len(llm.log)
    raw = store.alert_by_id[alert_id]
    bank = BankId(bank_id or raw["bank_id"])
    runner = ToolRunner(store, bank, parse_ts(raw["triggered_at"]), alert_id, ledger=ledger)
    first = runner.call(ToolCall(tool=ToolName.GET_ALERT, args={"alert_id": alert_id}))
    if isinstance(first, ToolCallError):
        raise PermissionError(first.message)
    alert: Alert = first.data  # type: ignore[assignment]
    outcome = plan(llm, alert)
    seen: set[str] = set()
    skipped: list[ToolCall] = []
    for call in outcome.plan.calls:
        sig = f"{call.tool.value}:{sorted(call.args.items())}"
        over = len(runner.results) + len(runner.errors) >= budget.max_tool_calls
        late = (time.perf_counter() - t0) > budget.max_seconds
        if sig in seen or over or late or call.tool is ToolName.GET_ALERT:
            skipped.append(call)
            continue
        seen.add(sig)
        runner.call(call)
    return AgentRun(alert=alert, outcome=outcome, results=list(runner.results), errors=list(runner.errors),
                    llm_calls=list(llm.log[n_logged:]), skipped=skipped, elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    runner=runner)
