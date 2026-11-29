# FraudLens contracts (v0.2.0; v0.1.0 frozen on D0, extended on D2)

These are the interfaces the three tracks build against. **Changing one needs a short team agreement**, an update on both language sides, and green tests on both sides.

| What | Python (source of truth) | TypeScript mirror | Tests |
|---|---|---|---|
| Primitives, enums, risk mapping | `fraudlens/contracts/common.py` | `ledger/shared/src/contracts.ts` | `tests/test_contracts.py` |
| Tool I/O | `fraudlens/contracts/tools.py` | (UI uses `InvestigationResult.tool_calls`) | same |
| Claims, verifier, result | `fraudlens/contracts/claims.py` | `contracts.ts` (UI subset) | same |
| Ledger records and events | `fraudlens/contracts/ledger.py` | `contracts.ts` | both |
| State machines | `contracts/state_machine.json` (shared file) | `stateMachine.ts` | both |
| Canonical JSON, fingerprint, Merkle | `fraudlens/contracts/crypto.py` | `ledger/shared/src/crypto.ts` | both, against `contracts/fixtures/crypto_vectors.json` |
| Golden examples | `contracts/fixtures/examples/*.json` (from `scripts/make_examples.py`) | use as UI/gateway mocks | Python |

## 1. Conventions

- **Money is integer paise.** ₹1 = 100. No floats for amounts, anywhere. The UI formats paise in Indian grouping (₹5,79,99,999.97).
- **Time is timezone-aware UTC**, serialised as ISO 8601. Naive datetimes are rejected.
- **Identifiers are masked tokens** (`ACC_0101`, `CUST_0012`, `DEV_0007`, `VPA_0003`). Real identifiers (IFSC + account number, VPA, device ID) exist only inside the data layer and are used for **fingerprints**. They never reach prompts, logs or the ledger.
- **Untrusted text** (remarks, notes) only appears as `{"untrusted_text": "..."}`. Prompts quote it; it is never treated as instructions.
- All models reject unknown fields (`extra="forbid"`) and are immutable.

## 2. Banks and orgs

| Bank | Role in demo | MSP |
|---|---|---|
| BankA | victim's bank | BankAMSP |
| BankB | receiving bank | BankBMSP |
| CoopBank | mule layer (11 accounts) | CoopBankMSP |
| BankC, BankD | background / onward layering | BankCMSP, BankDMSP |
| Regulator | observer (design + roadmap) | RegulatorMSP |
| LEA | law-enforcement liaison (design slide only) | LEAMSP |

## 3. Tools

All read-only, scoped to one bank (`bank_scope`). Each call returns a `ToolResult` envelope:

```
{call_id: "t3", tool: "fanout_check", tool_version: "0.1.0", bank_scope: "BankB",
 as_of: <utc>, args: {...}, data: <tool-specific>, alert_ref: "ALERT-0001"}
```

| Tool | `data` model | Notes |
|---|---|---|
| `get_alert` | `Alert` | `auto_signal_received` is true when an upstream signal matched |
| `account_profile` | `AccountProfile` | |
| `fanout_check` | `FanoutResult` | `transfers[]` include quoted remarks |
| `dormant_inflow_check` | `DormantInflowResult` | |
| `trace_funds` | `TraceResult` | pro-rata taint per hop; `truncated_reason = bank_boundary` + `exits_to_bank` when the trail leaves this bank |
| `similar_cases` | `SimilarCasesResult` | stable IDs `C-0001` |
| `playbook` | `PlaybookResult` | stable IDs `PB-<TYPOLOGY>-NN`, numeric `thresholds` for typology entailment |
| `hold_calculator` | `HoldCalculation` | args `account`, `from_txn_id?`; residual pro-rata taint in the account. `hold = min(traced, balance)`, `innocent = balance − hold` |
| `signal_lookup` | `SignalLookupResult` | fingerprint of the account, looked up on the ledger (recorded) |
| `device_links` (v0.2) | `DeviceLinksResult` | other accounts of this bank on the same device |
| `inflow_pattern` (v0.2) | `InflowPatternResult` | inflow count, senders, count within 10% below ₹50,000 |

v0.2 also adds `root_txn_id` and `root_ts` to `TraceResult`. `similar_cases` takes `account` and `k`; the feature vector is computed by code (`fraudlens/scoring/features.py`), never by the model.

**Typology entailment** (`fraudlens/verifier/entailment.py`, thresholds from `fraudlens/retrieval/playbooks.yaml`):

| Typology | Tool | Rule |
|---|---|---|
| FANOUT | fanout_check | at least 5 distinct recipients, window ≤ 60 min |
| DORMANT_INFLOW | dormant_inflow_check | 30+ days quiet (or none) and at least 20x the daily baseline |
| RAPID_PASS_THROUGH | trace_funds | at least 80% of the root left within 15 min |
| CIRCULAR_FLOW | trace_funds | a path returns to the root (3+ hops) |
| STRUCTURING | inflow_pattern | 5 or more near-threshold inflows |
| MULE_RING_SHARED_DEVICE | device_links | at least 2 other accounts share a device |

`ToolResult` parses `data` with the model for `tool`; a mismatch is a validation error.

## 4. Agent I/O

**Step 1: planner** → `PlannerOutput {calls[1..12], reasoning}`. If invalid twice, run the default tool sequence for the alert's rule.

**Step 2: narrative** → `AgentOutput {typologies, claims[], proposed_action, open_questions, disagreement?}`. The model never sets risk score, risk level or amounts.

**Claims.** `Claim {id: "cN", kind, text, refs[], typology?}`
- `refs`: `tN` (tool call in this run), `case:C-0001`, `pb:PB-FANOUT-03`.
- `text` is a template. Values come from placeholders `{{tN.dot.path}}` into `ToolResult.data`, with plain integers as list indices (`{{t5.paths.0.hops.1.to_account}}`).
- `numeric` claims need at least one placeholder. `typology` claims need `typology`.
- **Strict mode:** a number written as text (digits, `₹` amounts, `%`) passes only if it equals a value in the tool outputs the claim cites; account tokens and IDs pass if they appear verbatim in a cited output. Placeholders remain the preferred form. A planted wrong amount (the demo's ₹4,20,00,000) matches nothing and fails.
- **Ledger holds (v0.2):** `AckHold` records `held_amount_paise` (≤ requested); the API sets it to min(requested, current balance of the matched account).
- Rendering: fields ending in `_paise` → rupees; other numbers → as-is.

**Verifier checks** (`VerifierCheck`): `has_refs`, `refs_resolve`, `placeholders_resolve`, `no_literal_numbers`, `typology_entailed`, `hold_amount_matches`. One regeneration with the error list; claims still failing are `verified: false` (shown greyed out). Report `first_pass_rate` and `final_pass_rate`.

**Final:** `InvestigationResult`. `risk_level` must equal `risk_level_for(risk_score)`:

| score | level | shared `score_band` |
|---|---|---|
| ≥ 0.85 | critical | high |
| ≥ 0.70 | high | high |
| ≥ 0.40 | medium | medium |
| < 0.40 | low | low |

Auto-signal fires when `AUTO_SIGNAL=threshold` and `risk_score ≥ AUTO_SIGNAL_TAU` (default 0.70).

`Manifest` records model, prompt hash, tool versions, data snapshot hash, verifier version, evidence Merkle root and `fault_injected`. `sha256(canonical_json(to_hashable(manifest)))` is the on-chain `manifest_hash`.

## 5. Ledger

**Records:** `LedgerCase`, `EvidenceAnchor`, `Signal` (private data), `HoldRequest`, `LedgerEvent`.

**State machines** live in `contracts/state_machine.json`. Summary:

```
case:  OPENED ─AnchorEvidence→ EVIDENCE_ANCHORED ─RequestHold→ HOLDS_ACTIVE ─CloseCase→ CLOSED
       any non-closed ─EscalateCase / FlagMissedDeadline(keeper)→ ESCALATED ─CloseCase→ CLOSED
hold:  REQUESTED ─AckHold(holder)→ ACKED ─ReleaseHold(both)→ RELEASED
       REQUESTED ─RejectHold(holder)→ REJECTED
       REQUESTED ─FlagMissedDeadline(keeper)→ DEADLINE_MISSED ─AckHold/RejectHold(holder)→ …
       ACKED ─ExpireHold(keeper)→ EXPIRED
```

`by` is who may submit: `opener`, `requester`, `holder`, `both`, `any_bank` or `keeper`. On Fabric, `holder` and `both` are enforced with **state-based endorsement** on the hold key, set inside `RequestHold`. MockLedger enforces the same rules from the `X-Org-Msp` header.

**Time:** chaincode has no timers. Deadlines and expiry are checked on transitions using the transaction timestamp (rejected if more than ±5 min from the endorser clock). The keeper job submits `FlagMissedDeadline` and `ExpireHold`.

**Signals:**
- directed: written to the target bank's implicit org collection `_implicit_org_<MSP>`;
- each carries a random 16-byte `nonce` so the on-chain private-data hash is not brute-forceable;
- `LookupSignal` is a transaction that emits `SignalLookedUp`, so lookups are auditable;
- one private key per (fingerprint, source bank, typology): `sig:<fp>:<source MSP>:<typology>`. The latest signal
  wins, and a lookup does point reads over that fixed key set. Fabric forbids writes in a transaction after a
  private-data range query, and `LookupSignal` must write its audit event;
- on Fabric, `ShareSignal` is endorsed by the sender's and the target's peers, so the target holds the private data
  at commit without relying on gossip pull.

**Gateway REST** (same for MockLedger and FabricLedger). Headers `X-Org-Msp`, `X-Actor` (`analyst:<id>` or `system:<own MSP>`).

| Call | Route |
|---|---|
| openCase | `POST /cases` |
| anchorEvidence | `POST /cases/:case_id/evidence` |
| escalateCase / closeCase | `POST /cases/:case_id/escalate`, `/close` |
| getCase / history | `GET /cases/:case_id`, `/history` |
| shareSignal / lookupSignal | `POST /signals`, `GET /signals/:fingerprint` |
| requestHold | `POST /holds` |
| ackHold / rejectHold / approveRelease | `POST /holds/:hold_id/ack`, `/reject`, `/release` |
| getHold | `GET /holds/:hold_id` |
| listHolds | `GET /holds?msp=<MSP>` (holds where the org is requester or holder) |
| expireHold / flagMissedDeadline (keeper) | `POST /holds/:hold_id/expire`, `/flag-missed` |
| events | `GET /events`: Server-Sent Events stream of `LedgerEvent` (use `EventSource` in the UI); the last 100 events are replayed on connect |
| health | `GET /health` |

Errors: `{error, message}` with 400 `BAD_REQUEST`, 401 missing/unknown identity, 403 `FORBIDDEN`, 404 `NOT_FOUND`, 409 `BAD_STATE`.

**Mock only:** header `X-Mock-Now: <ISO UTC>` overrides the clock (demos, tests). The gateway adds a random `nonce` to `POST /signals` if the client omits it. On Fabric, `ShareSignal` and `LookupSignal` take their fields from the **transient map** (`signal`, `query`) so fingerprints never appear in transaction arguments.

## 6. Crypto

| Primitive | Definition |
|---|---|
| Canonical JSON | UTF-8, sorted ASCII keys, no whitespace, non-ASCII values kept. No floats: run `to_hashable` first (floats → `"%.6f"` strings, integral floats → ints) |
| Fingerprint | `hex(HMAC-SHA256(epoch_key, normalize(id)))`. normalize: `ACCT|<IFSC upper>|<digits>`, `VPA|<lower>`, `DEV|<lower>`. Key ≥ 32 bytes, rotated per epoch (`YYYY-MM`), never on-chain |
| Merkle | leaf = `SHA256(0x00‖canonical(item))`, node = `SHA256(0x01‖L‖R)`, an odd node is promoted unchanged. Proof = `[{side: "L"\|"R", hash}]` |

Evidence leaves are `to_hashable(tool_result_json)` for each tool call, in `call_id` order, followed by the `AgentOutput`.

## 7. Changing a contract

1. Edit the Python model (or `state_machine.json`).
2. Mirror the change in `ledger/shared/src/`.
3. Run `uv run python scripts/make_examples.py`. Only if crypto changed, also run `scripts/make_test_vectors.py`.
4. `uv run pytest` and `cd ledger && npm test && npm run typecheck`.
5. Bump `CONTRACTS_VERSION` on both sides and post in the team chat.
