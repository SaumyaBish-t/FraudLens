import { useEffect, useState } from "react";

import { api, subscribeLedger, type BankId, type Config, type LedgerEvent } from "./api.ts";
import AlertQueue from "./components/AlertQueue.tsx";
import CaseView from "./components/CaseView.tsx";
import Inbox from "./components/Inbox.tsx";
import { bankLabel } from "./banks.ts";

export type View = { name: "queue" } | { name: "case"; alertId: string } | { name: "inbox" };

const BANK_KEY = "fraudlens.bank";

function readBank(): BankId {
  try {
    return (localStorage.getItem(BANK_KEY) as BankId) || "BankB";
  } catch {
    return "BankB";
  }
}

export default function App() {
  const [config, setConfig] = useState<Config | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [bank, setBankState] = useState<BankId>(readBank);
  const [view, setView] = useState<View>({ name: "queue" });
  const [events, setEvents] = useState<LedgerEvent[]>([]);
  const [ledgerUp, setLedgerUp] = useState(false);

  useEffect(() => {
    api.config().then(setConfig).catch((e) => setError(String(e.message ?? e)));
  }, []);

  useEffect(() => {
    if (!config?.gateway_url) return;
    return subscribeLedger(config.gateway_url,
      (e) => setEvents((xs) => (xs.some((x) => x.event_id === e.event_id) ? xs : [e, ...xs].slice(0, 200))), setLedgerUp);
  }, [config?.gateway_url]);

  const setBank = (b: BankId) => {
    setBankState(b);
    setView({ name: "queue" });
    try {
      localStorage.setItem(BANK_KEY, b);
    } catch {
      /* private mode */
    }
  };

  const incomingCount = events.filter((e) => e.type === "HoldRequested" && e.payload.holding_msp === `${bank}MSP`).length;

  return (
    <>
      <header className="topbar">
        <div className="brand">
          <span className="brand-mark" aria-hidden>
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round">
              <circle cx="10.5" cy="10.5" r="6.5" />
              <path d="M20 20l-4.8-4.8" />
            </svg>
          </span>
          FraudLens
        </div>
        <nav className="nav" aria-label="Main">
          <button aria-current={view.name !== "inbox" ? "page" : undefined} onClick={() => setView({ name: "queue" })}>
            Alerts
          </button>
          <button aria-current={view.name === "inbox" ? "page" : undefined} onClick={() => setView({ name: "inbox" })}>
            Hold requests{incomingCount ? ` (${incomingCount})` : ""}
          </button>
        </nav>
        <div className="spacer" />
        <span className="status-dot hide-sm" data-on={ledgerUp || undefined} title={config?.gateway_url ?? "no gateway"}>
          {config?.ledger ? (ledgerUp ? "Ledger live" : "Ledger connecting") : "Ledger offline"}
        </span>
        <div className="bank-switch" role="group" aria-label="Signed in as">
          {(config?.banks ?? ["BankA", "BankB", "CoopBank"]).slice(0, 3).map((b) => (
            <button key={b} aria-pressed={b === bank} onClick={() => setBank(b as BankId)}>
              {bankLabel(b)}
            </button>
          ))}
        </div>
      </header>
      <main className="page">
        {error && (
          <div className="error">
            Could not reach the FraudLens API: {error}. Start it with <span className="mono">uv run fraudlens serve</span>.
          </div>
        )}
        {config && view.name === "queue" && (
          <AlertQueue bank={bank} config={config} events={events} onOpen={(alertId) => setView({ name: "case", alertId })} />
        )}
        {config && view.name === "case" && (
          <CaseView key={view.alertId} alertId={view.alertId} bank={bank} config={config} events={events}
                    onBack={() => setView({ name: "queue" })} />
        )}
        {config && view.name === "inbox" && <Inbox bank={bank} config={config} events={events} />}
      </main>
    </>
  );
}
