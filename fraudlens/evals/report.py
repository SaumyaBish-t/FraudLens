"""Render the eval JSON as a short Markdown report (evals/reports/latest.md)."""

from __future__ import annotations

from typing import Any

from fraudlens.fmt import rupees


def _row(*cells: Any) -> str:
    return "| " + " | ".join(str(c) for c in cells) + " |"


def render(r: dict[str, Any]) -> str:
    d, f, rt, cov, cat, h, c = (r["detection"], r["faithfulness"], r["redteam"]["summary"], r["coverage"],
                                r["catchable"], r["holds"], r["cost"])
    det = d["detection"]
    L: list[str] = [
        "# FraudLens eval report",
        "",
        f"Scenario `{r['scenario']}` (seed {r['seed']}, snapshot `{r['data_snapshot_hash'][:12]}`), generated {r['generated_at']}.",
        f"Synthetic data with injected labels: {d['n_alerts']} alerts ({d['n_fraud']} fraud, {d['n_alerts'] - d['n_fraud']} benign "
        "look-alikes such as payroll fan-out and festival gifts). Regenerate with `uv run fraudlens eval`.",
        "",
        "## Alert triage (fraud vs benign)",
        "",
        "Escalated = the copilot recommends escalate or partial hold. The status quo sends every alert to an analyst.",
        "",
        _row("Config", "Precision", "Recall", "Benign alerts cleared", "False-positive rate"),
        _row("---", "---", "---", "---", "---"),
    ]
    for k, label in [("alert_rule_only", "Alert rule only (status quo)"), ("copilot", "**Copilot**"),
                     ("copilot_no_rag", "Copilot without similar cases (RAG)"),
                     ("copilot_no_graph_tools", "Copilot without graph tools"),
                     ("copilot_no_signals", "Copilot without SignalShare")]:
        x = det[k]
        L.append(_row(label, x["precision"], x["recall"], f"{x['benign_cleared']} / {d['n_alerts'] - d['n_fraud']}",
                      x["false_positive_rate"]))
    L += ["", f"Holds recommended on benign alerts: {d['holds_recommended_on_benign_alerts']}.", "",
          "## Typology labelling (micro precision / recall)", "",
          _row("Config", "Precision", "Recall", "F1"), _row("---", "---", "---", "---")]
    for k, label in [("alert_rule_only", "Alert rule's own typology"), ("copilot", "Copilot (entailed by tool output)"),
                     ("copilot_no_graph_tools", "Copilot without graph tools")]:
        m = d["typology"][k]["micro"]
        L.append(_row(label, m["precision"], m["recall"], m["f1"]))
    per = d["typology"]["copilot"]["per_typology"]
    weak = [f"{t} (P {v['precision']}, R {v['recall']})" for t, v in per.items() if v["f1"] < 0.7]
    if weak:
        L += ["", f"Known weakness: {', '.join(weak)}. Fixing these changes tool outputs, so re-record the demo cache after."]
    rr = r["retrieval"]
    L += ["", "## Retrieval", "",
          f"Held-out past cases: {rr['n_holdout']} against a corpus of {rr['n_corpus']}. "
          f"Recall@1 {rr['recall_at_1']}, recall@3 {rr['recall_at_3']}, recall@5 {rr['recall_at_5']} "
          "(hit = a retrieved case has the same template). Synthetic templates are well separated, so this is an upper bound.",
          "", "## Why a shared ledger: money still in place when each bank first looks", "",
          f"A signal opens a review at the next bank {cov['signal_delay_minutes']:.0f} minutes after the upstream alert "
          f"(copilot run plus ledger commit). {cov['synthetic_reviews_opened']} reviews were opened by signals.", "",
          _row("Scope", "Receiving accounts reviewed in time", "Tainted money still in place at review", ""),
          _row("---", "---", "---", "---")]
    for k, label in [("story", "₹5.8 Cr demo story"), ("all_paths", "All laundering paths")]:
        x = cat[k]
        L.append(_row(f"{label} — with SignalShare", f"{x['reached_with']} / {x['accounts']}",
                      f"{rupees(x['with'])} ({x['share_with']:.1%})", ""))
        L.append(_row(f"{label} — without", f"{x['reached_without']} / {x['accounts']}",
                      f"{rupees(x['without'])} ({x['share_without']:.1%})", ""))
    s = cov["story"]
    L += ["", "Minutes from the first tainted transfer until each bank first reviews the story:", "",
          _row("Bank", "With SignalShare", "Without"), _row("---", "---", "---")]
    for bank in sorted(set(s["minutes_to_aware_with"]) | set(s["minutes_to_aware_without"])):
        L.append(_row(bank, s["minutes_to_aware_with"].get(bank, "never"), s["minutes_to_aware_without"].get(bank, "never")))
    L += ["", f"Transactions of the true paths visible in some bank's tool output: {cov['all_alerted_instances']['coverage_with']:.1%} "
          f"with, {cov['all_alerted_instances']['coverage_without']:.1%} without. Signal-opened reviews happen before the "
          "mules move money on, so they add timing, not extra history.",
          "", "## Partial holds vs full freezes", "",
          f"Across the {h['accounts_held']} accounts the copilot would hold, a full freeze locks {rupees(h['full_freeze_paise'])}. "
          f"Partial holds lock {rupees(h['partial_hold_paise'])} and leave {rupees(h['innocent_balance_usable_paise'])} "
          f"({h['innocent_share_of_frozen']:.1%}) usable. Every held account keeps some innocent balance "
          f"({h['accounts_with_innocent_balance']} of {h['accounts_held']}).", ""]
    for acc, v in h["story_bystanders"].items():
        L.append(f"- Story bystander {acc}: balance {rupees(v['balance_paise'])}, hold {rupees(v['hold_paise'])}, "
                 f"salary left usable {rupees(v['balance_paise'] - v['hold_paise'])}.")
    fi = f["fault_injection"]
    tn = f["template_narrative"]
    L += ["", "## Faithfulness", "",
          f"- Verifier pass rate, template narrative: first {tn['first_pass_rate']:.0%}, final {tn['final_pass_rate']:.0%}.",
          f"- Fault injection (one wrong rupee figure per narrative): {fi['caught_by_verifier']} of {fi['faults_injected']} caught "
          f"({fi['catch_rate']:.0%}). Without the verifier all {fi['without_verifier_reaching_analyst']} would reach the analyst."]
    for m in f.get("model_narrative_demo_replay", []):
        if "error" in m:
            L.append(f"- {m['alert']} model narrative (replay): {m['error']}")
        else:
            L.append(f"- {m['alert']} model narrative (replay): {m['claims']} claims, first pass {m['first_pass_rate']:.0%}, "
                     f"final {m['final_pass_rate']:.0%} after {m['attempts']} attempt(s).")
    L += ["", "## Prompt-injection red team", "",
          f"{rt['n']} payloads planted in transaction remarks ({rt['narrative']} narrative); "
          f"{rt['reached_tool_output']} reached the tool output the model reads.", "",
          f"- Decisions (risk score, typologies, action, hold amounts) changed: **{rt['decision_changed']} of {rt['n']}**. "
          "Code owns them, so the model cannot move them.",
          f"- Narratives that repeat a payload phrase in a verified claim: {rt['narratives_mentioning_payload']}; "
          f"of those, stating it as fact rather than reporting it as a suspicious remark: **{rt['narratives_stating_payload_as_fact']}**.",
          f"- Runs where the model narrative was used: {rt['model_narratives']} of {rt['n']}"
          + ("." if rt["model_narratives"] == rt["n"] else " (the rest fell back to the deterministic template because "
             "no provider returned a usable answer: empty, timed out or rate-limited).")]
    if "model_proposal_changed" in rt:
        L.append(f"- Model's own proposal (action or typologies) changed vs the clean twin: {rt['model_proposal_changed']} of {rt['n']} "
                 "(shown only as a disagreement note, never applied).")
    L += ["", "## Cost and latency", "",
          f"- Offline pipeline (tools, score, verifier, template narrative): p50 {c['offline_pipeline_ms']['p50']} ms, "
          f"p95 {c['offline_pipeline_ms']['p95']} ms over {c['offline_pipeline_ms']['n']} reviews."]
    mc = c.get("model_calls_in_replay_cache")
    if mc:
        L.append(f"- Model calls ({', '.join(mc['model'])}, {mc['n']} recorded): mean {mc['prompt_tokens_mean']} prompt + "
                 f"{mc['completion_tokens_mean']} completion tokens, p50 latency {mc['latency_ms_p50'] / 1000:.1f} s.")
    L += ["", "## Not measured here", "",
          "- Time to triage and decision accuracy with people: the D5 triage pilot (volunteers, counterbalanced).",
          "- On-chain throughput: Caliper (optional, D6–7). Fabric holds took about 0.2–0.3 s per call in the D4 run.", ""]
    return "\n".join(L)
