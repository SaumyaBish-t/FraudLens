// Typed client for the FraudLens API (/api, proxied by Vite) and the ledger gateway's SSE stream.
import type { BankId, HoldRequest, InvestigationResult, LedgerEvent, RiskLevel } from "../../ledger/shared/src/contracts.ts";

export type { BankId, HoldRequest, InvestigationResult, LedgerEvent, RiskLevel };

export interface Config {
  banks: BankId[];
  gateway_url: string | null;
  ledger: boolean;
  auto_signal: string;
  auto_signal_tau: number;
  llm_providers: string[];
  demo_mode: string;
  demo_key: boolean;
  story: Record<string, string>;
  scenario_now: string;
}

export interface AlertRow {
  alert_id: string;
  bank_id: BankId;
  account: string;
  rule_id: string;
  rule_name: string;
  triggered_at: string;
  demo: boolean;
  investigated: boolean;
  risk_score: number | null;
  risk_level: RiskLevel | null;
}

export interface GraphNode { id: string; label: string; bank: string; own: boolean; kind: "account" | "cash"; alert: boolean }
export interface GraphEdge {
  id: string; source: string; target: string; amount_paise: number; tainted_paise: number; share: number;
  ts: string; label: string; crosses_bank: boolean; root?: boolean;
}

export interface Extras {
  risk: { score: number; level: RiskLevel; fired: Record<string, string>; fired_call_ids: Record<string, string>;
          rule_score: number; case_score: number; signal_bonus: number; benign_discount: number };
  narrator_source: "model" | "template";
  narrator_errors: string[];
  fault_claim_id: string | null;
  first_attempt: Array<{ claim_id: string; rendered: string; passed: boolean; messages: string[] }>;
  llm_calls: Array<{ purpose: string; provider: string; ok: boolean; latency_ms: number }>;
  tool_errors: Array<{ tool: string; message: string }>;
  signals_sent: Array<{ target_bank: string; account: string; signal_id: string | null; error: string | null }>;
  planner: { used_default: boolean; attempts: number; reasoning: string };
}

export interface Investigation {
  result: InvestigationResult;
  extras: Extras;
  graph: { bank: string; nodes: GraphNode[]; edges: GraphEdge[]; exits: string[] };
  ledger_case_id: string | null;
}

export interface IncomingHold extends HoldRequest {
  account: string | null;
  balance_paise: number | null;
  holdable_paise: number | null;
}

const inflight = new Map<string, Promise<Investigation>>();

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...init });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.detail ?? body.message ?? `${res.status} ${res.statusText}`);
  return body as T;
}

export const api = {
  config: () => req<Config>("/api/config"),
  alerts: (bank: BankId) => req<AlertRow[]>(`/api/alerts?bank=${bank}`),
  investigate: (alert_id: string, opts: { fault_inject?: boolean; use_model?: boolean; refresh?: boolean } = {}) => {
    // one request per alert+options at a time (React StrictMode runs effects twice in dev)
    const key = JSON.stringify([alert_id, opts]);
    let p = inflight.get(key);
    if (!p) {
      p = req<Investigation>("/api/investigations", { method: "POST", body: JSON.stringify({ alert_id, ...opts }) })
        .finally(() => inflight.delete(key));
      inflight.set(key, p);
    }
    return p;
  },
  hold: (alert_id: string, analyst: string) =>
    req<{ case_id: string; internal: Array<{ account: string; amount_paise: number }>; requested: Array<{ hold_id: string; account: string; bank: string; amount_paise: number }> }>(
      "/api/decisions/hold", { method: "POST", body: JSON.stringify({ alert_id, analyst }) }),
  escalate: (alert_id: string, analyst: string, reason: string) =>
    req<{ case_id: string; state: string }>("/api/decisions/escalate", { method: "POST", body: JSON.stringify({ alert_id, analyst, reason }) }),
  dismiss: (alert_id: string, analyst: string) =>
    req<{ dismissed: boolean }>("/api/decisions/dismiss", { method: "POST", body: JSON.stringify({ alert_id, analyst }) }),
  incoming: (bank: BankId) => req<IncomingHold[]>(`/api/holds/incoming?bank=${bank}`),
  holdAction: (action: "ack" | "reject" | "release", hold_id: string, bank: BankId, analyst: string, reason = "") =>
    req<{ hold: HoldRequest }>(`/api/holds/${action}`, { method: "POST", body: JSON.stringify({ hold_id, bank, analyst, reason }) }),
  ledgerCase: (case_id: string) =>
    req<{ case: { case: { case_id: string; state: string; opened_by: string; hold_ids: string[] }; holds: HoldRequest[];
                  anchors: Array<{ merkle_root: string; manifest_hash: string; leaf_count: number; anchored_by: string; ts: string }> };
          history: LedgerEvent[]; accounts: Record<string, string | null>; alert_id: string | null }>(`/api/ledger/cases/${case_id}`),
  proof: (alert_id: string, index: number) =>
    req<{ root: string; index: number; item: unknown; proof: Array<{ side: "L" | "R"; hash: string }>; leaf_count: number }>(
      `/api/investigations/${alert_id}/proof/${index}`),
};

/** Subscribe to ledger events (gateway SSE). Returns an unsubscribe function. */
export function subscribeLedger(gatewayUrl: string, onEvent: (e: LedgerEvent) => void, onStatus: (up: boolean) => void): () => void {
  const es = new EventSource(`${gatewayUrl}/events`);
  es.onopen = () => onStatus(true);
  es.onerror = () => onStatus(false);
  const handler = (m: MessageEvent) => {
    try {
      onEvent(JSON.parse(m.data) as LedgerEvent);
    } catch {
      /* ignore malformed */
    }
  };
  for (const t of ["CaseOpened", "EvidenceAnchored", "SignalShared", "SignalLookedUp", "HoldRequested", "HoldAcked",
                   "HoldRejected", "HoldReleaseApproved", "HoldReleased", "HoldExpired", "HoldDeadlineMissed",
                   "CaseEscalated", "CaseClosed"]) es.addEventListener(t, handler);
  return () => es.close();
}

// ------------------------------------------------------------------ formatting

export function rupees(paise: number): string {
  const neg = paise < 0;
  const abs = Math.abs(Math.trunc(paise));
  const r = Math.floor(abs / 100);
  const p = String(abs % 100).padStart(2, "0");
  return `${neg ? "-" : ""}₹${r.toLocaleString("en-IN")}.${p}`;
}

/** Compact Indian units for headlines: ₹5.80 Cr, ₹52.7 L. */
export function rupeesShort(paise: number): string {
  const r = paise / 100;
  if (r >= 1e7) return `₹${(r / 1e7).toFixed(2)} Cr`;
  if (r >= 1e5) return `₹${(r / 1e5).toFixed(1)} L`;
  return rupees(paise);
}

export function timeAgo(iso: string, now: string): string {
  const s = (new Date(now).getTime() - new Date(iso).getTime()) / 1000;
  if (s < 0) return "just now";
  if (s < 60) return `${Math.round(s)}s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
}

export function timeUntil(iso: string): string {
  const s = (new Date(iso).getTime() - Date.now()) / 1000;
  if (s <= 0) return "overdue";
  if (s < 60) return `in ${Math.round(s)}s`;
  if (s < 3600) return `in ${Math.round(s / 60)} min`;
  if (s < 86400) return `in ${Math.round(s / 3600)} h`;
  return `in ${Math.round(s / 86400)} d`;
}

export const TYPOLOGY_LABEL: Record<string, string> = {
  FANOUT: "Rapid fan-out",
  DORMANT_INFLOW: "Dormant inflow",
  RAPID_PASS_THROUGH: "Pass-through",
  CIRCULAR_FLOW: "Circular flow",
  STRUCTURING: "Structuring",
  MULE_RING_SHARED_DEVICE: "Mule ring (shared device)",
};

export const EVENT_LABEL: Record<string, string> = {
  CaseOpened: "Case opened",
  EvidenceAnchored: "Evidence anchored",
  SignalShared: "Signal shared",
  SignalLookedUp: "Signal looked up",
  HoldRequested: "Hold requested",
  HoldAcked: "Hold acknowledged",
  HoldRejected: "Hold rejected",
  HoldReleaseApproved: "Release approved",
  HoldReleased: "Hold released",
  HoldExpired: "Hold expired",
  HoldDeadlineMissed: "Deadline missed",
  CaseEscalated: "Case escalated",
  CaseClosed: "Case closed",
};
