// Loads contracts/state_machine.json, the single source of truth shared with Python.
import machine from "../../../contracts/state_machine.json" with { type: "json" };

export type Who = "opener" | "requester" | "holder" | "both" | "any_bank" | "keeper";

export interface Transition {
  from: string;
  to: string;
  fn: string;
  by: Who;
}

interface Machine {
  initial: string;
  terminal: string[];
  transitions: Transition[];
}

export const STATE_MACHINE = machine as unknown as { version: string; case: Machine; hold: Machine };

export function findTransition(kind: "case" | "hold", from: string, fn: string): Transition | undefined {
  return STATE_MACHINE[kind].transitions.find((t) => t.from === from && t.fn === fn);
}
