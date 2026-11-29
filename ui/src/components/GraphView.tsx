import cytoscape from "cytoscape";
import { useEffect, useRef } from "react";

import type { Investigation } from "../api.ts";
import { bankLabel } from "../banks.ts";

function css(name: string): string {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#888";
}

export default function GraphView({ graph }: { graph: Investigation["graph"] }) {
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!ref.current) return;
    const accent = css("--accent"), info = css("--info"), text = css("--text"), muted = css("--text-muted");
    const surface = css("--surface"), faint = css("--text-faint"), danger = css("--danger"), border = css("--border-strong");
    const cy = cytoscape({
      container: ref.current,
      elements: [
        ...graph.nodes.map((n) => ({
          data: { ...n, display: n.kind === "cash" ? "Cash" : n.own ? n.label : `${n.label}\n${bankLabel(n.bank)}` },
          classes: [n.own ? "own" : "other", n.kind, n.alert ? "alert" : ""].join(" "),
        })),
        ...graph.edges.map((e) => ({
          data: { ...e, w: 1.5 + 6 * Math.min(1, e.share * (e.root ? 1 : 4)) },
          classes: [e.crosses_bank ? "cross" : "", e.root ? "root" : ""].join(" "),
        })),
      ],
      style: [
        { selector: "node", style: {
          "background-color": surface, "border-width": 2, "border-color": border, label: "data(display)",
          "font-family": "JetBrains Mono, monospace", "font-size": 9, color: muted, "text-wrap": "wrap",
          "text-valign": "bottom", "text-margin-y": 5, width: 18, height: 18 } },
        { selector: "node.own", style: { "border-color": accent, "background-color": accent } },
        { selector: "node.other", style: { "border-color": info, "border-style": "dashed" } },
        { selector: "node.cash", style: { shape: "round-rectangle", "border-color": faint, "background-color": faint, width: 16, height: 12 } },
        { selector: "node.alert", style: { width: 28, height: 28, "border-width": 4, "border-color": danger, color: text,
                                          "font-weight": 600, "font-size": 10 } },
        { selector: "edge", style: {
          width: "data(w)", "line-color": accent, "target-arrow-color": accent, "target-arrow-shape": "triangle",
          "curve-style": "bezier", opacity: 0.75, label: "data(label)", "font-size": 8, color: muted,
          "text-background-color": surface, "text-background-opacity": 1, "text-background-padding": "2px",
          "font-family": "JetBrains Mono, monospace", "text-rotation": "autorotate" } },
        { selector: "edge.cross", style: { "line-style": "dashed", "line-color": info, "target-arrow-color": info } },
        { selector: "edge.root", style: { "line-color": danger, "target-arrow-color": danger, opacity: 0.9 } },
      ],
      layout: { name: "breadthfirst", directed: true, spacingFactor: 1.05, padding: 24,
                roots: graph.edges.filter((e) => e.root).map((e) => `#${e.source}`).join(", ") || undefined } as cytoscape.LayoutOptions,
      wheelSensitivity: 0.2,
      minZoom: 0.3,
      maxZoom: 2.5,
    });
    const many = graph.edges.length > 14;
    if (many) cy.edges().not(".root").style("label", "");
    return () => cy.destroy();
  }, [graph]);

  if (graph.nodes.length === 0) {
    return <div className="graph empty">No money trail visible from this bank yet.</div>;
  }
  return (
    <>
      <div ref={ref} className="graph" role="img" aria-label={`Money trail with ${graph.nodes.length} accounts`} />
      <div className="legend">
        <span><i style={{ background: "var(--danger)" }} />Alert account / incoming funds</span>
        <span><i style={{ background: "var(--accent)" }} />This bank</span>
        <span><i style={{ border: "2px dashed var(--info)" }} />Other bank (trail stops at the boundary)</span>
        <span><i style={{ background: "var(--text-faint)", borderRadius: 3 }} />Cash withdrawal</span>
      </div>
    </>
  );
}
