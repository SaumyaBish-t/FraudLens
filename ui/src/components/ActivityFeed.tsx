import { EVENT_LABEL, rupees, type LedgerEvent } from "../api.ts";
import { bankLabel } from "../banks.ts";

function detail(e: LedgerEvent): string {
  const p = e.payload as Record<string, unknown>;
  const org = (m: unknown) => bankLabel(String(m ?? "").replace(/MSP$/, ""));
  switch (e.type) {
    case "SignalShared":
      return `${org(e.msp)} → ${org(p.target_msp)} · ${String(p.typology)} · ${String(p.score_band)}${p.auto ? " · auto" : ""}`;
    case "SignalLookedUp":
      return `${org(e.msp)} checked a fingerprint · ${String(p.matches)} match(es)`;
    case "HoldRequested":
      return `${org(e.msp)} → ${org(p.holding_msp)} · ${rupees(Number(p.amount_paise))}`;
    case "EvidenceAnchored":
      return `Merkle root ${String(p.merkle_root).slice(0, 12)}… · ${String(p.leaf_count)} items`;
    case "HoldAcked":
      return `${org(e.msp)} acknowledged${p.late ? " (late)" : ""}${p.held_amount_paise !== undefined ? ` · held ${rupees(Number(p.held_amount_paise))}` : ""}`;
    case "HoldRejected":
      return `${org(e.msp)}: ${String(p.reason)}`;
    default:
      return org(e.msp);
  }
}

export default function ActivityFeed({ events, title }: { events: LedgerEvent[]; title: string }) {
  return (
    <aside className="card card-pad">
      <h2>{title}</h2>
      {events.length === 0 ? (
        <p className="muted" style={{ margin: 0 }}>
          Events appear here live as banks share signals, anchor evidence and coordinate holds.
        </p>
      ) : (
        <ul className="feed">
          {events.slice(0, 40).map((e) => (
            <li key={e.event_id}>
              <div>
                <div className="t">{EVENT_LABEL[e.type] ?? e.type}</div>
                <div className="muted" style={{ fontSize: 12.5 }}>{detail(e)}</div>
                <div className="mono faint" style={{ fontSize: 11 }}>{e.tx_id.slice(0, 22)} · {e.actor}</div>
              </div>
            </li>
          ))}
        </ul>
      )}
    </aside>
  );
}
