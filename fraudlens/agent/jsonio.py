"""Pull one JSON value (object or array) out of a model reply (code fences, prose before/after)."""

from __future__ import annotations

import json
from typing import Any

_PAIRS = {"{": "}", "[": "]"}


def _scan(s: str, start: int) -> Any:
    stack: list[str] = []
    in_str = esc = False
    for i in range(start, len(s)):
        c = s[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c in _PAIRS:
            stack.append(_PAIRS[c])
        elif c in "}]":
            if not stack or stack.pop() != c:
                raise ValueError("unbalanced")
            if not stack:
                return json.loads(s[start : i + 1])
    raise ValueError("unterminated")


def extract_json(text: str) -> Any:
    """Return the first complete JSON object or array in ``text``. Raises ValueError if none."""
    s = text.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[1] if "\n" in s else ""
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3]
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    i = 0
    while True:
        starts = [p for p in (s.find("{", i), s.find("[", i)) if p != -1]
        if not starts:
            break
        start = min(starts)
        try:
            return _scan(s, start)
        except (ValueError, json.JSONDecodeError):
            i = start + 1
    raise ValueError("no JSON object found in model output")
