"""`fraudlens` command line. Subcommands are filled in from D1 onwards."""

from __future__ import annotations

import argparse
import json

from .contracts import CONTRACTS_VERSION


def main() -> None:
    parser = argparse.ArgumentParser(prog="fraudlens")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("version", help="print contracts version")
    inv = sub.add_parser("investigate", help="plan + run tools for an alert (narrative and verifier arrive on D2)")
    inv.add_argument("alert_id")
    inv.add_argument("--data", default="data/rs5_8cr")
    inv.add_argument("--json", action="store_true", help="print full tool results as JSON")
    gen = sub.add_parser("generate", help="generate synthetic data (D1, owner: P1)")
    gen.add_argument("--scenario", default="fraudlens/datagen/scenarios/rs5_8cr.yaml")
    gen.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    if args.cmd == "version":
        print(CONTRACTS_VERSION)
    elif args.cmd == "generate":
        from .datagen.generator import generate

        out, meta = generate(args.scenario, seed=args.seed)
        print(f"wrote {out}")
        print(json.dumps(meta["counts"], indent=1))
        print("story alerts:", json.dumps(meta["story"]["alerts"]))
    elif args.cmd == "investigate":
        _investigate(args)
    elif args.cmd is None:
        parser.print_help()
    else:
        raise SystemExit(f"'{args.cmd}' is not implemented yet (see PLAN.md section 5)")


def _rupees(paise: int) -> str:
    r, p = divmod(int(paise), 100)
    s = str(r)
    if len(s) > 3:  # Indian grouping: 12,34,56,789
        head, tail = s[:-3], s[-3:]
        head = ",".join([head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1])
        s = f"{head},{tail}"
    return f"₹{s}.{p:02d}"


def _investigate(args) -> None:
    from .agent.llm_port import from_env
    from .agent.loop import investigate_tools
    from .tools import Store

    store = Store(args.data)
    llm = from_env()
    run = investigate_tools(store, args.alert_id, llm)
    a = run.alert
    print(f"{a.alert_id}  {a.bank_id.value}  {a.account}  {a.rule_id}  {a.rule_name}")
    print(f"plan: {'DEFAULT' if run.used_default_plan else 'model'} (attempts={run.outcome.attempts}) "
          f"llm={[(c.provider, c.ok) for c in run.llm_calls]}")
    for e in run.outcome.errors:
        print(f"  planner note: {e[:160]}")
    for r in run.results:
        d = r.data.model_dump(mode="json")
        if args.json:
            print(f"{r.call_id} {r.tool.value} {json.dumps(d, ensure_ascii=False)}")
            continue
        summary = {k: v for k, v in d.items() if not isinstance(v, (list, dict))}
        for k, v in list(summary.items()):
            if k.endswith("_paise") and isinstance(v, int):
                summary[k] = _rupees(v)
        if "paths" in d:
            summary["paths"] = len(d["paths"])
            summary["exits"] = sorted({p["exits_to_bank"] for p in d["paths"] if p["exits_to_bank"]})
        print(f"{r.call_id} {r.tool.value}: {json.dumps(summary, ensure_ascii=False)}")
    for e in run.errors:
        print(f"ERR {e.call.tool.value}: {e.message}")
    print(f"done in {run.elapsed_ms} ms (narrative + verifier: D2)")


if __name__ == "__main__":
    main()
