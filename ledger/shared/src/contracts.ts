// Mirror of fraudlens/contracts/*.py (frozen on D0). Change both sides together; see docs/contracts.md.
// String-literal unions instead of `enum` so files run under `node --experimental-strip-types`.

export const CONTRACTS_VERSION = "0.1.0";

// ------------------------------------------------------------------ primitives

/** Integer paise. ₹1 = 100. Never floats. */
export type Paise = number;
/** ISO 8601 UTC, e.g. "2026-12-01T10:15:00Z". */
export type UtcIso = string;
export type Sha256Hex = string;

export const BANK_IDS = ["BankA", "BankB", "CoopBank", "BankC", "BankD"] as const;
export type BankId = (typeof BANK_IDS)[number];
export const ORG_MSPS = [...BANK_IDS.map((b) => `${b}MSP` as const), "RegulatorMSP", "LEAMSP"] as const;
export type MspId = (typeof ORG_MSPS)[number];
/** "analyst:<cert-id>" | "system:<MSP>" | "keeper" */
export type Actor = string;

export const TYPOLOGIES = [
  "FANOUT",
  "DORMANT_INFLOW",
  "RAPID_PASS_THROUGH",
  "CIRCULAR_FLOW",
  "STRUCTURING",
  "MULE_RING_SHARED_DEVICE",
] as const;
export type Typology = (typeof TYPOLOGIES)[number];

export type ScoreBand = "low" | "medium" | "high";
export type RiskLevel = "low" | "medium" | "high" | "critical";

export const ID_PATTERNS = {
  account: /^ACC_\d{4,6}$/,
  alert: /^ALERT-\d{4,6}$/,
  pastCase: /^C-\d{4,6}$/,
  ledgerCase: /^LC-[0-9a-f]{12}$/,
  hold: /^H-[0-9a-f]{12}$/,
  signal: /^S-[0-9a-f]{12}$/,
  playbook: /^PB-[A-Z_]+-\d{2}$/,
  sha256: /^[0-9a-f]{64}$/,
  nonce: /^[0-9a-f]{32}$/,
  epoch: /^\d{4}-\d{2}$/,
} as const;

// ------------------------------------------------------------------ ledger records

export const CASE_STATES = ["OPENED", "EVIDENCE_ANCHORED", "HOLDS_ACTIVE", "ESCALATED", "CLOSED"] as const;
export type CaseState = (typeof CASE_STATES)[number];

export const HOLD_STATES = ["REQUESTED", "ACKED", "REJECTED", "DEADLINE_MISSED", "RELEASED", "EXPIRED"] as const;
export type HoldState = (typeof HOLD_STATES)[number];

export interface LedgerCase {
  case_id: string;
  opened_by: MspId;
  alert_ref_hash: Sha256Hex;
  state: CaseState;
  created_at: UtcIso;
  updated_at: UtcIso;
  hold_ids: string[];
}

export interface EvidenceAnchor {
  case_id: string;
  merkle_root: Sha256Hex;
  manifest_hash: Sha256Hex;
  leaf_count: number;
  anchored_by: MspId;
  actor: Actor;
  ts: UtcIso;
}

/** Private data. Stored in the target bank's implicit org collection; never on the public ledger. */
export interface Signal {
  signal_id: string;
  fingerprint: Sha256Hex;
  epoch: string;
  typology: Typology;
  score_band: ScoreBand;
  source_msp: MspId;
  target_msp: MspId | null;
  actor: Actor;
  nonce: string;
  ts: UtcIso;
}

export interface HoldRequest {
  hold_id: string;
  case_id: string;
  requesting_msp: MspId;
  holding_msp: MspId;
  account_fingerprint: Sha256Hex;
  amount_paise: Paise;
  expiry_at: UtcIso;
  ack_deadline_at: UtcIso;
  state: HoldState;
  reason: string | null;
  release_approvals: MspId[];
}

export const LEDGER_EVENT_TYPES = [
  "CaseOpened",
  "EvidenceAnchored",
  "SignalShared",
  "SignalLookedUp",
  "HoldRequested",
  "HoldAcked",
  "HoldRejected",
  "HoldReleaseApproved",
  "HoldReleased",
  "HoldExpired",
  "HoldDeadlineMissed",
  "CaseEscalated",
  "CaseClosed",
] as const;
export type LedgerEventType = (typeof LEDGER_EVENT_TYPES)[number];

export interface LedgerEvent {
  event_id: string;
  type: LedgerEventType;
  tx_id: string;
  msp: MspId;
  actor: Actor;
  ts: UtcIso;
  case_id: string | null;
  hold_id: string | null;
  payload: Record<string, unknown>; // never PII
}

// ------------------------------------------------------------------ gateway REST (MockLedger and FabricLedger)

/** Every request carries header `X-Org-Msp` (demo identity) and `X-Actor`. Fabric uses the org cert instead. */
export interface LedgerPort {
  openCase(req: { alert_ref_hash: Sha256Hex }): Promise<LedgerCase>;
  anchorEvidence(req: { case_id: string; merkle_root: Sha256Hex; manifest_hash: Sha256Hex; leaf_count: number }): Promise<EvidenceAnchor>;
  shareSignal(req: { target_msp: MspId; fingerprint: Sha256Hex; epoch: string; typology: Typology; score_band: ScoreBand }): Promise<{ signal_id: string }>;
  lookupSignal(req: { fingerprint: Sha256Hex }): Promise<Signal[]>; // recorded as a SignalLookedUp event
  requestHold(req: {
    case_id: string;
    holding_msp: MspId;
    account_fingerprint: Sha256Hex;
    amount_paise: Paise;
    expiry_at: UtcIso;
    ack_deadline_at: UtcIso;
  }): Promise<HoldRequest>;
  ackHold(req: { hold_id: string }): Promise<HoldRequest>;
  rejectHold(req: { hold_id: string; reason: string }): Promise<HoldRequest>;
  approveRelease(req: { hold_id: string }): Promise<HoldRequest>; // RELEASED once both requester and holder approved
  escalateCase(req: { case_id: string; reason: string }): Promise<LedgerCase>;
  closeCase(req: { case_id: string }): Promise<LedgerCase>;
  getCase(case_id: string): Promise<{ case: LedgerCase; holds: HoldRequest[]; anchors: EvidenceAnchor[] }>;
  history(case_id: string): Promise<LedgerEvent[]>;
}

export const REST_ROUTES = {
  openCase: "POST /cases",
  anchorEvidence: "POST /cases/:case_id/evidence",
  escalateCase: "POST /cases/:case_id/escalate",
  closeCase: "POST /cases/:case_id/close",
  getCase: "GET /cases/:case_id",
  history: "GET /cases/:case_id/history",
  shareSignal: "POST /signals",
  lookupSignal: "GET /signals/:fingerprint",
  requestHold: "POST /holds",
  ackHold: "POST /holds/:hold_id/ack",
  rejectHold: "POST /holds/:hold_id/reject",
  approveRelease: "POST /holds/:hold_id/release",
  events: "WS /events",
} as const;

// ------------------------------------------------------------------ copilot result (subset the UI renders)

export type ClaimKind = "numeric" | "typology" | "context" | "recommendation";
export type ActionType = "dismiss" | "escalate" | "request_partial_hold";

export interface Claim {
  id: string;
  kind: ClaimKind;
  text: string; // template with {{tN.path}} placeholders
  refs: string[]; // "tN" | "case:C-0001" | "pb:PB-FANOUT-03"
  typology: Typology | null;
}

export interface RenderedClaim {
  claim: Claim;
  rendered_text: string;
  verified: boolean;
}

export interface HoldLine {
  account: string;
  bank_id: BankId;
  hold_amount_paise: Paise;
  source_call_id: string;
}

export interface InvestigationResult {
  alert_id: string;
  bank_id: BankId;
  risk_score: number;
  risk_level: RiskLevel;
  typologies: Typology[];
  claims: RenderedClaim[];
  narrative: string;
  recommended_action: { type: ActionType; holds: HoldLine[]; rationale_claim_ids: string[] };
  open_questions: string[];
  disagreement: string | null;
  tool_calls: Array<{ call_id: string; tool: string; tool_version: string; bank_scope: BankId; as_of: UtcIso; args: Record<string, unknown>; data: unknown; alert_ref: string | null }>;
  verifier: { verifier_version: string; strict: boolean; attempts: number; first_pass_rate: number; final_pass_rate: number; verdicts: Array<{ claim_id: string; passed: boolean; failed_checks: string[]; messages: string[] }> };
  manifest: Record<string, unknown>;
  used_default_plan: boolean;
}
