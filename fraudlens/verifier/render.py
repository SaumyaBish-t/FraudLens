"""Resolve {{tN.path}} placeholders against logged tool outputs and format the values."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from fraudlens.contracts.claims import PLACEHOLDER_RE, Claim
from fraudlens.contracts.tools import ToolResult
from fraudlens.fmt import rupees


UNIT_AFTER_RUPEES = re.compile(r"(₹[0-9,]+\.[0-9]{2})\s+(?:paise|rupees|inr|rs\.?)(?![A-Za-z])", re.IGNORECASE)


class Resolver:
    def __init__(self, results: list[ToolResult]):
        self.by_id = {r.call_id: r for r in results}
        self._json: dict[str, Any] = {}

    def data(self, call_id: str) -> Any:
        if call_id not in self._json:
            self._json[call_id] = self.by_id[call_id].data.model_dump(mode="json")
        return self._json[call_id]

    def resolve(self, call_id: str, path: str) -> tuple[Any, str]:
        """Return (value, last field name). Raises KeyError with a readable message."""
        if call_id not in self.by_id:
            raise KeyError(f"{call_id} is not a tool call in this run")
        cur: Any = self.data(call_id)
        last = ""
        for part in path.split("."):
            if isinstance(cur, list):
                if not part.isdigit() or int(part) >= len(cur):
                    raise KeyError(f"{call_id}.{path}: index {part} out of range")
                cur = cur[int(part)]
            elif isinstance(cur, dict):
                if part not in cur:
                    raise KeyError(f"{call_id}.{path}: no field '{part}'")
                cur = cur[part]
                last = part
            else:
                raise KeyError(f"{call_id}.{path}: cannot index into a value")
        if isinstance(cur, (dict, list)):
            raise KeyError(f"{call_id}.{path} is not a single value")
        return cur, last


def format_value(field: str, v: Any) -> str:
    if v is None:
        return "none"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, int) and field.endswith("_paise"):
        return rupees(v)
    if isinstance(v, int):
        return f"{v:,}"
    if isinstance(v, float):
        if field in ("share", "similarity", "traced_share"):
            return f"{v:.0%}"
        return f"{v:,.2f}".rstrip("0").rstrip(".")
    if isinstance(v, str) and len(v) >= 20 and v[4] == "-" and v[10] == "T":
        try:
            d = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return d.strftime("%d %b %Y %H:%M:%S UTC")
        except ValueError:
            return v
    return str(v)


def render(claim: Claim, resolver: Resolver) -> tuple[str, list[str]]:
    errors: list[str] = []

    def sub(m) -> str:
        try:
            v, field = resolver.resolve(m.group(1), m.group(2))
        except KeyError as e:
            errors.append(str(e).strip("'\""))
            return "[?]"
        return format_value(field, v)

    text = PLACEHOLDER_RE.sub(sub, claim.text)
    text = UNIT_AFTER_RUPEES.sub(lambda m: m.group(1), text)  # "₹1,000.00 paise" -> "₹1,000.00"
    return text, errors
