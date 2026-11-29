import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import {
  canonicalJson,
  fingerprint,
  merkleProof,
  merkleRoot,
  normalizeIdentifier,
  toHashable,
  verifyMerkleProof,
  type IdKind,
  type Json,
} from "../src/crypto.ts";
import { STATE_MACHINE, findTransition } from "../src/stateMachine.ts";
import { CASE_STATES, HOLD_STATES } from "../src/contracts.ts";

const vectors = JSON.parse(
  readFileSync(fileURLToPath(new URL("../../../contracts/fixtures/crypto_vectors.json", import.meta.url)), "utf8"),
);
const key = Buffer.from(vectors.hmac_key_hex, "hex");

test("fingerprints match Python", () => {
  for (const v of vectors.fingerprints as Array<{ kind: IdKind; value: string; ifsc?: string; normalized: string; fingerprint: string }>) {
    assert.equal(normalizeIdentifier(v.kind, v.value, v.ifsc), v.normalized);
    assert.equal(fingerprint(key, v.kind, v.value, v.ifsc), v.fingerprint);
  }
});

test("canonical JSON matches Python", () => {
  for (const v of vectors.canonical_json as Array<{ input: Json; output: string }>) {
    assert.equal(canonicalJson(v.input).toString("utf8"), v.output);
  }
});

test("toHashable matches Python", () => {
  for (const v of vectors.to_hashable as Array<{ input: Json; output: Json }>) {
    assert.deepEqual(toHashable(v.input), v.output);
  }
});

test("canonical JSON rejects floats", () => {
  assert.throws(() => canonicalJson({ a: 1.5 }));
});

test("Merkle roots and proofs match Python", () => {
  for (const set of vectors.merkle as Array<{ items: Json[]; root: string; proofs: unknown[] }>) {
    assert.equal(merkleRoot(set.items), set.root);
    set.items.forEach((item, i) => {
      assert.deepEqual(merkleProof(set.items, i), set.proofs[i]);
      assert.ok(verifyMerkleProof(item, merkleProof(set.items, i), set.root));
    });
    assert.ok(!verifyMerkleProof({ tampered: true }, merkleProof(set.items, 0), set.root));
  }
});

test("state machine uses only declared states", () => {
  const caseStates = new Set<string>(CASE_STATES);
  const holdStates = new Set<string>(HOLD_STATES);
  for (const t of STATE_MACHINE.case.transitions) assert.ok(caseStates.has(t.from) && caseStates.has(t.to), JSON.stringify(t));
  for (const t of STATE_MACHINE.hold.transitions) assert.ok(holdStates.has(t.from) && holdStates.has(t.to), JSON.stringify(t));
  assert.equal(findTransition("hold", "REQUESTED", "AckHold")?.by, "holder");
});
