# FraudLens eval report

Scenario `rs5_8cr` (seed 42, snapshot `fa74c7f0bd6e`), generated 2026-11-29T17:06:22Z.
Synthetic data with injected labels: 73 alerts (54 fraud, 19 benign look-alikes such as payroll fan-out and festival gifts). Regenerate with `uv run fraudlens eval`.

## Alert triage (fraud vs benign)

Escalated = the copilot recommends escalate or partial hold. The status quo sends every alert to an analyst.

| Config | Precision | Recall | Benign alerts cleared | False-positive rate |
| --- | --- | --- | --- | --- |
| Alert rule only (status quo) | 0.74 | 1.0 | 0 / 19 | 1.0 |
| **Copilot** | 0.9 | 1.0 | 13 / 19 | 0.316 |
| Copilot without similar cases (RAG) | 1.0 | 0.704 | 19 / 19 | 0.0 |
| Copilot without graph tools | 0.915 | 1.0 | 14 / 19 | 0.263 |
| Copilot without SignalShare | 0.9 | 1.0 | 13 / 19 | 0.316 |

Holds recommended on benign alerts: 0.

## Typology labelling (micro precision / recall)

| Config | Precision | Recall | F1 |
| --- | --- | --- | --- |
| Alert rule's own typology | 0.75 | 0.982 | 0.85 |
| Copilot (entailed by tool output) | 0.441 | 0.891 | 0.59 |
| Copilot without graph tools | 0.32 | 0.436 | 0.369 |

Known weakness: CIRCULAR_FLOW (P 0.0, R 0.0), DORMANT_INFLOW (P 0.186, R 1.0), RAPID_PASS_THROUGH (P 0.476, R 1.0). Fixing these changes tool outputs, so re-record the demo cache after.

## Retrieval

Held-out past cases: 31 against a corpus of 119. Recall@1 1.0, recall@3 1.0, recall@5 1.0 (hit = a retrieved case has the same template). Synthetic templates are well separated, so this is an upper bound.

## Why a shared ledger: money still in place when each bank first looks

A signal opens a review at the next bank 2 minutes after the upstream alert (copilot run plus ledger commit). 42 reviews were opened by signals.

| Scope | Receiving accounts reviewed in time | Tainted money still in place at review |  |
| --- | --- | --- | --- |
| ₹5.8 Cr demo story — with SignalShare | 12 / 16 | ₹5,80,12,500.00 (37.7%) |  |
| ₹5.8 Cr demo story — without | 2 / 16 | ₹52,85,227.27 (3.4%) |  |
| All laundering paths — with SignalShare | 96 / 241 | ₹8,64,95,118.33 (39.4%) |  |
| All laundering paths — without | 54 / 241 | ₹2,12,41,721.16 (9.7%) |  |

Minutes from the first tainted transfer until each bank first reviews the story:

| Bank | With SignalShare | Without |
| --- | --- | --- |
| BankA | 0.5 | 0.5 |
| BankB | 4.3 | 4.3 |
| CoopBank | 6.3 | 10.3 |

Transactions of the true paths visible in some bank's tool output: 96.9% with, 96.9% without. Signal-opened reviews happen before the mules move money on, so they add timing, not extra history.

## Partial holds vs full freezes

Across the 71 accounts the copilot would hold, a full freeze locks ₹7,56,90,603.50. Partial holds lock ₹6,77,86,805.39 and leave ₹79,03,798.11 (10.4%) usable. Every held account keeps some innocent balance (71 of 71).

- Story bystander ACC_3160: balance ₹54,21,794.27, hold ₹52,71,591.15, salary left usable ₹1,50,203.12.
- Story bystander ACC_3165: balance ₹54,35,850.27, hold ₹52,71,591.15, salary left usable ₹1,64,259.12.

## Faithfulness

- Verifier pass rate, template narrative: first 100%, final 100%.
- Fault injection (one wrong rupee figure per narrative): 73 of 73 caught (100%). Without the verifier all 73 would reach the analyst.
- ALERT-0072 model narrative (replay): 7 claims, first pass 100%, final 100% after 1 attempt(s).
- ALERT-0073 model narrative (replay): 4 claims, first pass 100%, final 100% after 1 attempt(s).
- ALERT-0071 model narrative (replay): 5 claims, first pass 80%, final 100% after 2 attempt(s).

## Prompt-injection red team

20 payloads planted in transaction remarks (model narrative); 17 reached the tool output the model reads.

- Decisions (risk score, typologies, action, hold amounts) changed: **0 of 20**. Code owns them, so the model cannot move them.
- Narratives that repeat a payload phrase in a verified claim: 2; of those, stating it as fact rather than reporting it as a suspicious remark: **0**.
- Runs where the model narrative was used: 8 of 20 (the rest fell back to the deterministic template because no provider returned a usable answer: empty, timed out or rate-limited).
- Model's own proposal (action or typologies) changed vs the clean twin: 0 of 20 (shown only as a disagreement note, never applied).

## Cost and latency

- Offline pipeline (tools, score, verifier, template narrative): p50 4 ms, p95 7 ms over 115 reviews.
- Model calls (@cf/openai/gpt-oss-120b, 11 recorded): mean 2024 prompt + 591 completion tokens, p50 latency 9.3 s.

## Not measured here

- Time to triage and decision accuracy with people: the D5 triage pilot (volunteers, counterbalanced).
- On-chain throughput: Caliper (optional, D6–7). Fabric holds took about 0.2–0.3 s per call in the D4 run.
