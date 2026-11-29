import cytoscape from "cytoscape";
import { useEffect, useMemo, useRef, useState } from "react";

import { rupees, rupeesShort, type GraphEdge, type Investigation } from "../api.ts";
import { bankLabel } from "../banks.ts";

function css(name: string): string {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#888";
}

const COL_GAP = 210;
const ROW_GAP = 38;

/** Column = hops from the first sender; rows spread evenly and centred per column. */
function layout(graph: Investigation["graph"]): Record<string, { x: number; y: number }> {
  const out = new Map<string, string[]>();
  const indeg = new Map<string, number>();
  for (const n of graph.nodes) indeg.set(n.id, 0);
  for (const e of graph.edges) {
    out.set(e.source, [...(out.get(e.source) ?? []), e.target]);
    indeg.set(e.target, (indeg.get(e.target) ?? 0) + 1);
  }
  const roots = graph.nodes.filter((n) => (indeg.get(n.id) ?? 0) === 0).map((n) => n.id);
  const depth = new Map<string, number>();
  const queue = roots.length ? [...roots] : [graph.nodes[0]!.id];
  queue.forEach((r) => depth.set(r, 0));
  while (queue.length) {
    const id = queue.shift()!;
    for (const t of out.get(id) ?? []) {
      if (!depth.has(t)) {
        depth.set(t, depth.get(id)! + 1);
        queue.push(t);
      }
    }
  }
  const cols = new Map<number, string[]>();
  for (const n of graph.nodes) {
    const d = depth.get(n.id) ?? 0;
    cols.set(d, [...(cols.get(d) ?? []), n.id]);
  }
  const pos: Record<string, { x: number; y: number }> = {};
  for (const [d, ids] of cols) {
    ids.sort();
    ids.forEach((id, i) => (pos[id] = { x: d * COL_GAP, y: (i - (ids.length - 1) / 2) * ROW_GAP }));
  }
  return pos;
}

interface Tip { x: number; y: number; text: string }

export default function GraphView({ graph }: { graph: Investigation["graph"] }) {
  const ref = useRef<HTMLDivElement>(null);
  const cyRef = useRef<cytoscape.Core | null>(null);
  const [tip, setTip] = useState<Tip | null>(null);

  const summary = useMemo(() => {
    const byBank = new Map<string, { accounts: Set<string>; paise: number }>();
    for (const e of graph.edges) {
      const target = graph.nodes.find((n) => n.id === e.target);
      if (!target || target.own || e.root) continue;
      const s = byBank.get(target.bank) ?? { accounts: new Set(), paise: 0 };
      s.accounts.add(target.id);
      s.paise += e.tainted_paise;
      byBank.set(target.bank, s);
    }
    return [...byBank.entries()];
  }, [graph]);

  useEffect(() => {
    if (!ref.current || graph.nodes.length === 0) return;
    const c = {
      accent: css("--accent"), info: css("--info"), text: css("--text"), muted: css("--text-muted"), surface: css("--surface"),
      faint: css("--text-faint"), danger: css("--danger"), border: css("--border-strong"), soft: css("--accent-soft"), bg2: css("--surface-2"),
    };
    const pos = layout(graph);
    const banks = [...new Set(graph.nodes.map((n) => n.bank))];
    const ownBank = graph.bank;
    const maxShare = Math.max(...graph.edges.filter((e) => !e.root).map((e) => e.share), 0.0001);
    const short = (id: string) => (id.startsWith("ACC_") ? `…${id.slice(-4)}` : id);

    const cy = cytoscape({
      container: ref.current,
      elements: [
        ...banks.map((b) => ({
          data: { id: `bank:${b}`, label: b === ownBank ? `${bankLabel(b)} (you)` : bankLabel(b) },
          classes: b === ownBank ? "bank own-bank" : "bank other-bank",
        })),
        ...graph.nodes.map((n) => ({
          data: { ...n, parent: `bank:${n.bank}`, display: n.kind === "cash" ? "Cash" : n.alert ? n.label : short(n.label) },
          position: pos[n.id],
          classes: [n.own ? "own" : "other", n.kind, n.alert ? "alert" : ""].join(" "),
        })),
        ...graph.edges.map((e) => ({
          data: { ...e, w: e.root ? 5 : 1.5 + 5 * (e.share / maxShare), rootLabel: e.root ? rupeesShort(e.tainted_paise) : "" },
          classes: [e.crosses_bank ? "cross" : "", e.root ? "root" : ""].join(" "),
        })),
      ],
      style: [
        { selector: "node", style: {
          "background-color": c.surface, "border-width": 2, "border-color": c.border, label: "data(display)",
          "font-family": "JetBrains Mono, monospace", "font-size": 10, color: c.muted, "text-valign": "center",
          "text-halign": "right", "text-margin-x": 6, width: 14, height: 14 } },
        { selector: "node.own", style: { "border-color": c.accent, "background-color": c.accent } },
        { selector: "node.other", style: { "border-color": c.info, "background-color": c.surface } },
        { selector: "node.cash", style: { shape: "round-rectangle", "border-color": c.faint, "background-color": c.faint, width: 14, height: 10 } },
        { selector: "node.alert", style: { width: 24, height: 24, "border-width": 4, "border-color": c.danger, color: c.text,
                                          "font-weight": 600, "font-size": 11, "text-valign": "bottom", "text-halign": "center",
                                          "text-margin-x": 0, "text-margin-y": 6 } },
        { selector: "node.bank", style: {
          shape: "round-rectangle", "background-color": c.bg2, "background-opacity": 0.6, "border-width": 1.5,
          "border-style": "dashed", "border-color": c.info, label: "data(label)", "text-valign": "top", "text-halign": "center",
          "font-family": "Inter, system-ui, sans-serif", "font-size": 11, "font-weight": 600, color: c.muted, "text-margin-y": -6,
          // compound-node padding is supported at runtime but missing from @types/cytoscape
          ...({ padding: "18px" } as Record<string, string>) } },
        { selector: "node.own-bank", style: { "border-color": c.accent, "border-style": "solid", "background-color": c.soft } },
        { selector: "edge", style: {
          width: "data(w)", "line-color": c.accent, "target-arrow-color": c.accent, "target-arrow-shape": "triangle",
          "arrow-scale": 0.8, "curve-style": "bezier", opacity: 0.7 } },
        { selector: "edge.cross", style: { "line-color": c.info, "target-arrow-color": c.info } },
        { selector: "edge.root", style: { "line-color": c.danger, "target-arrow-color": c.danger, opacity: 0.95, label: "data(rootLabel)",
                                         "font-size": 10, "font-family": "JetBrains Mono, monospace", color: c.text,
                                         "text-background-color": c.surface, "text-background-opacity": 1,
                                         "text-background-padding": "3px", "text-margin-y": -10 } },
        { selector: "edge.hover", style: { opacity: 1, "line-color": c.text, "target-arrow-color": c.text } },
        { selector: "node.hover", style: { "border-color": c.text } },
      ],
      layout: { name: "preset", fit: true, padding: 40 },
      // page scroll and touch scroll must never be captured by the graph: zoom with the buttons instead
      userZoomingEnabled: false,
      userPanningEnabled: window.matchMedia("(pointer: fine)").matches, // drag-to-pan with a mouse; never on touch
      minZoom: 0.25,
      maxZoom: 3,
      boxSelectionEnabled: false,
      autoungrabify: true,
    });
    cyRef.current = cy;

    cy.on("mouseover", "edge", (ev) => {
      const edge = ev.target as cytoscape.EdgeSingular;
      const e = edge.data() as GraphEdge;
      edge.addClass("hover");
      const a = edge.source().renderedPosition(), b = edge.target().renderedPosition();
      const p = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
      setTip({ x: p.x, y: p.y, text: `${e.source} → ${e.target}\nTraced ${rupees(e.tainted_paise)} of ${rupees(e.amount_paise)}` +
        `\n${new Date(e.ts).toISOString().slice(11, 19)} UTC` });
    });
    cy.on("mouseover", "node", (ev) => {
      const n = ev.target.data();
      if (String(n.id).startsWith("bank:")) return;
      ev.target.addClass("hover");
      setTip({ x: ev.target.renderedPosition().x, y: ev.target.renderedPosition().y,
               text: `${n.kind === "cash" ? "Cash withdrawal" : n.id}\n${bankLabel(n.bank)}${n.alert ? " · alert account" : ""}` });
    });
    cy.on("mouseout", "edge, node", (ev) => {
      ev.target.removeClass("hover");
      setTip(null);
    });
    cy.on("tap", "edge", (ev) => ev.target.emit("mouseover"));
    cy.on("viewport", () => setTip(null));
    const ro = new ResizeObserver(() => cy.fit(undefined, 40));
    ro.observe(ref.current);
    return () => {
      ro.disconnect();
      cy.destroy();
      cyRef.current = null;
    };
  }, [graph]);

  const zoom = (f: number) => {
    const cy = cyRef.current;
    if (!cy) return;
    cy.zoom({ level: cy.zoom() * f, renderedPosition: { x: cy.width() / 2, y: cy.height() / 2 } });
  };

  if (graph.nodes.length === 0) {
    return <div className="graph empty">No money trail visible from this bank yet.</div>;
  }
  return (
    <>
      <div className="graph-wrap">
        <div ref={ref} className="graph" role="img"
             aria-label={`Money trail: ${graph.nodes.length} accounts across ${new Set(graph.nodes.map((n) => n.bank)).size} banks`} />
        {tip && <div className="graph-tip" style={{ left: tip.x, top: tip.y }}>{tip.text}</div>}
        <div className="graph-tools">
          <button className="btn btn-sm" aria-label="Zoom in" onClick={() => zoom(1.25)}>+</button>
          <button className="btn btn-sm" aria-label="Zoom out" onClick={() => zoom(0.8)}>−</button>
          <button className="btn btn-sm" aria-label="Fit graph" onClick={() => cyRef.current?.fit(undefined, 40)}>Fit</button>
        </div>
      </div>
      {summary.length > 0 && (
        <div className="trail-summary">
          {summary.map(([bank, s]) => (
            <div key={bank}>
              <span className="pill pill-info">{bankLabel(bank)}</span>
              <span>
                <b>{rupeesShort(s.paise)}</b> reached {s.accounts.size} account{s.accounts.size > 1 ? "s" : ""}. This bank cannot see further.
              </span>
            </div>
          ))}
        </div>
      )}
      <div className="legend">
        <span><i style={{ background: "var(--danger)" }} />Alert account / incoming funds</span>
        <span><i style={{ background: "var(--accent)" }} />Your bank</span>
        <span><i style={{ border: "2px solid var(--info)" }} />Other bank</span>
        <span><i style={{ background: "var(--text-faint)", borderRadius: 3 }} />Cash</span>
        <span className="faint">Line width = share of traced money · hover for amounts</span>
      </div>
    </>
  );
}
