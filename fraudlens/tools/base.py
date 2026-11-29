"""Tool registry and runner.

Each tool: a name, a Pydantic args model (validated, also shown to the planner as JSON
schema) and a pure function ``(ToolContext, args) -> data model``. The runner wraps the
result in a ``ToolResult`` envelope with a fresh ``call_id`` (t1, t2, ...).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, ValidationError

from fraudlens.contracts.common import BankId
from fraudlens.contracts.tools import ToolCall, ToolName, ToolResult
from fraudlens.tools.store import BankView, OutOfScope, Store

TOOL_VERSION = "0.1.0"


class ToolError(Exception):
    """A tool refused or failed. The agent sees the message; nothing is executed."""


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


@dataclass
class ToolContext:
    view: BankView
    as_of: datetime  # tools never see transfers after this instant
    alert_ref: str | None = None
    ledger: Any | None = None  # LedgerClient for signal_lookup (read-only lookups)


@dataclass(frozen=True)
class ToolSpec:
    name: ToolName
    args_model: type[Args]
    fn: Callable[[ToolContext, Any], BaseModel]
    description: str


REGISTRY: dict[ToolName, ToolSpec] = {}


def tool(name: ToolName, args_model: type[Args], description: str):
    def deco(fn):
        REGISTRY[name] = ToolSpec(name, args_model, fn, description)
        return fn

    return deco


@dataclass
class ToolCallError:
    call: ToolCall
    message: str


@dataclass
class ToolRunner:
    store: Store
    bank_id: BankId
    as_of: datetime
    alert_ref: str | None = None
    ledger: Any | None = None
    results: list[ToolResult] = field(default_factory=list)
    errors: list[ToolCallError] = field(default_factory=list)
    _n: int = 0

    @property
    def ctx(self) -> ToolContext:
        return ToolContext(view=self.store.view(self.bank_id.value), as_of=self.as_of, alert_ref=self.alert_ref,
                           ledger=self.ledger)

    def call(self, call: ToolCall) -> ToolResult | ToolCallError:
        spec = REGISTRY.get(call.tool)
        if spec is None:
            return self._fail(call, f"tool {call.tool} is not available yet")
        try:
            args = spec.args_model.model_validate(call.args)
        except ValidationError as e:
            return self._fail(call, f"invalid args for {call.tool}: {e.errors(include_url=False)}")
        try:
            data = spec.fn(self.ctx, args)
        except (ToolError, OutOfScope) as e:
            return self._fail(call, str(e))
        self._n += 1
        res = ToolResult(
            call_id=f"t{self._n}",
            tool=call.tool,
            tool_version=TOOL_VERSION,
            bank_scope=self.bank_id,
            as_of=self.as_of,
            args=args.model_dump(mode="json"),
            data=data,
            alert_ref=self.alert_ref,
        )
        self.results.append(res)
        return res

    def _fail(self, call: ToolCall, message: str) -> ToolCallError:
        err = ToolCallError(call, message)
        self.errors.append(err)
        return err


def tool_catalog() -> list[dict[str, Any]]:
    """Compact description of available tools for the planner prompt."""
    out = []
    for spec in REGISTRY.values():
        schema = spec.args_model.model_json_schema()
        props = {k: {kk: vv for kk, vv in v.items() if kk in ("type", "default", "minimum", "maximum", "anyOf")}
                 for k, v in schema.get("properties", {}).items()}
        out.append({"tool": spec.name.value, "description": spec.description, "args": props,
                    "required": schema.get("required", [])})
    return out
