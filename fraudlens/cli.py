"""`fraudlens` command line. Subcommands are filled in from D1 onwards."""

from __future__ import annotations

import argparse
import json

from .contracts import CONTRACTS_VERSION


def main() -> None:
    parser = argparse.ArgumentParser(prog="fraudlens")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("version", help="print contracts version")
    inv = sub.add_parser("investigate", help="investigate an alert: tools, risk score, verified narrative, recommended action")
    inv.add_argument("alert_id")
    inv.add_argument("--data", default="data/rs5_8cr")
    inv.add_argument("--json", action="store_true", help="print the full InvestigationResult as JSON")
    inv.add_argument("--fault", action="store_true", help="demo: inject one wrong number for the verifier to catch")
    inv.add_argument("--template", action="store_true", help="use the deterministic narrative (no model)")
    inv.add_argument("--no-ledger", action="store_true", help="do not use the ledger gateway even if it is running")
    rec = sub.add_parser("record-demo", help="run the story alerts with the live model and fill the replay cache")
    rec.add_argument("--data", default="data/rs5_8cr")
    srv = sub.add_parser("serve", help="run the API for the analyst UI")
    srv.add_argument("--data", default="data/rs5_8cr")
    srv.add_argument("--port", type=int, default=8000)
    srv.add_argument("--replay", action="store_true", help="offline demo: serve model answers from the replay cache only")
    ev = sub.add_parser("eval", help="run the offline eval harness; writes evals/reports/latest.{json,md}")
    ev.add_argument("--data", default="data/rs5_8cr")
    ev.add_argument("--out", default="evals/reports")
    ev.add_argument("--redteam-model", action="store_true",
                    help="red team with the live model narrative (records to evals/cache/redteam, replays on reruns)")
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
    elif args.cmd == "eval":
        _eval(args)
    elif args.cmd == "record-demo":
        _record_demo(args)
    elif args.cmd == "serve":
        import os

        import uvicorn

        os.environ.setdefault("FRAUDLENS_DATA", args.data)
        if args.replay:  # offline demo: answer every model call from demo/replay_cache, never touch the network
            os.environ["DEMO_MODE"] = "replay"
            os.environ["LLM_PROVIDER_ORDER"] = "replay"
            print("replay mode: model answers come from demo/replay_cache (record with: uv run fraudlens record-demo)")
        uvicorn.run("fraudlens.api.app:app", host="127.0.0.1", port=args.port)
    elif args.cmd is None:
        parser.print_help()
    else:
        raise SystemExit(f"'{args.cmd}' is not implemented yet (see PLAN.md section 5)")


def _eval(args) -> None:
    from pathlib import Path

    from .agent.llm_port import LLM, ReplayCache, from_env
    from .evals.harness import run_all
    from .evals.report import render
    from .tools import Store

    store = Store(args.data)
    rt_llm = None
    if args.redteam_model:
        live = from_env()
        # record mode: first answer wins and is kept, so a rerun replays the same red-team narratives
        rt_llm = LLM(providers=live.providers, cache=ReplayCache("evals/cache/redteam"), mode="record",
                     max_tokens=live.max_tokens)
        if not live.providers:
            rt_llm.mode = "replay"
            print("no live provider: replaying evals/cache/redteam")
    rep = run_all(store, cache_dir=Path("demo/replay_cache"), redteam_llm=rt_llm)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "latest.json").write_text(json.dumps(rep, indent=1, default=str), encoding="utf-8")
    (out / "latest.md").write_text(render(rep), encoding="utf-8")
    print(f"wrote {out / 'latest.md'} and latest.json in {rep['eval_seconds']} s")


DEMO_ORDER = ["step1", "mule_layer", "step0"]  # Bank B first: its auto-signals reach Co-op Bank before Co-op investigates


def _record_demo(args) -> None:
    """Record every model call the demo makes, so DEMO_MODE=replay runs offline and instantly."""
    import os

    from .agent.investigate import investigate
    from .agent.llm_port import from_env
    from .ledger_client import MemorySignalLedger
    from .tools import Store

    os.environ["DEMO_MODE"] = "record"
    store = Store(args.data)
    llm = from_env()
    if not llm.providers:
        raise SystemExit("record-demo needs a live provider (NIM or Cloudflare keys in .env)")
    ledger = MemorySignalLedger()  # same signal visibility as the gateway, so prompts match the live demo
    ids = store.meta["story"]["alerts"]
    for key in DEMO_ORDER:
        for fault in (False, True):
            b = investigate(store, ids[key], llm, ledger=ledger, fault_inject=fault, auto_signal="threshold")
            ok = [c for c in b.run.llm_calls if c.ok and c.provider != "replay"]
            print(f"{ids[key]} ({key}) fault={fault}: plan={'default' if b.result.used_default_plan else 'model'} "
                  f"narrative={b.narrator_source} verified={b.result.verifier.final_pass_rate:.0%} "
                  f"model calls recorded={len(ok)}")
    n = len(list(llm.cache.dir.glob("*.json"))) if llm.cache else 0
    print(f"replay cache: {n} entries in {llm.cache.dir if llm.cache else '-'}. Present with DEMO_MODE=replay.")


def _investigate(args) -> None:
    from .agent.investigate import investigate
    from .agent.llm_port import from_env
    from .fmt import rupees
    from .ledger_client import LedgerClient
    from .tools import Store

    store = Store(args.data)
    llm = from_env()
    ledger = None
    if not args.no_ledger:
        lc = LedgerClient()
        ledger = lc if lc.health() else None
    b = investigate(store, args.alert_id, llm, ledger=ledger, fault_inject=args.fault or None,
                    use_model_narrative=not args.template)
    r = b.result
    if args.json:
        print(json.dumps({"result": r.model_dump(mode="json"), "extras": b.extras()}, ensure_ascii=False, indent=1))
        return
    print(f"{r.alert_id}  {r.bank_id.value}  risk {r.risk_score:.2f} ({r.risk_level.value})  "
          f"typologies: {', '.join(t.value for t in r.typologies) or 'none'}")
    print(f"plan: {'default' if r.used_default_plan else 'model'} | narrative: {b.narrator_source} | "
          f"ledger: {'on' if ledger else 'off'} | tools: {len(r.tool_calls)}")
    rk = b.risk
    print(f"score = rules {rk.rule_score} x discount {rk.benign_discount} + cases {rk.case_score} + signal {rk.signal_bonus}")
    if b.fault_claim_id:
        bad = next(v for v in b.first_attempt if v.claim_id == b.fault_claim_id)
        print(f"FAULT INJECTED in {bad.claim_id}: '{bad.rendered}'  -> verifier: {'; '.join(bad.verdict.messages)}")
    v = r.verifier
    print(f"verifier: first pass {v.first_pass_rate:.0%}, final {v.final_pass_rate:.0%} (attempts {v.attempts})")
    for c in r.claims:
        mark = "OK " if c.verified else "?? "
        print(f"  {mark}{c.claim.id} [{','.join(c.claim.refs)}] {c.rendered_text}")
    a = r.recommended_action
    print(f"action: {a.type.value}")
    for h in a.holds:
        print(f"  hold {h.account} @ {h.bank_id.value}: {rupees(h.hold_amount_paise)} (from {h.source_call_id})")
    for s_ in b.signals_sent:
        print(f"  signal -> {s_.target_bank} for {s_.account}: {s_.signal_id or s_.error}")
    for e in b.narrator_errors:
        print(f"  narrator note: {e[:160]}")
    print(f"evidence merkle root {r.manifest.evidence_merkle_root[:16]}...  ({len(b.evidence_items)} leaves)")


if __name__ == "__main__":
    main()
