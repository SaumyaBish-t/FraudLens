"""Playbook store (YAML, stable IDs) used by the `playbook` tool and the verifier."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml

from fraudlens.contracts.common import Typology
from fraudlens.contracts.tools import PlaybookRule

PATH = Path(__file__).with_name("playbooks.yaml")


@lru_cache(maxsize=1)
def load() -> dict[Typology, list[PlaybookRule]]:
    raw = yaml.safe_load(PATH.read_text(encoding="utf-8"))
    out: dict[Typology, list[PlaybookRule]] = {}
    for typ, rules in raw.items():
        t = Typology(typ)
        out[t] = [PlaybookRule(playbook_id=r["id"], typology=t, title=r["title"], text=r["text"].strip(),
                               thresholds={k: float(v) for k, v in (r.get("thresholds") or {}).items()})
                  for r in rules]
    return out


@lru_cache(maxsize=1)
def by_id() -> dict[str, PlaybookRule]:
    return {r.playbook_id: r for rules in load().values() for r in rules}


def primary_thresholds(t: Typology) -> dict[str, float]:
    rules = load().get(t, [])
    return dict(rules[0].thresholds) if rules else {}
