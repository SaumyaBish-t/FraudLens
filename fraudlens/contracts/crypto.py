"""Canonical JSON, identifier fingerprints and Merkle trees.

These three must produce byte-identical results in Python and TypeScript
(ledger/shared/src/crypto.ts). Both are tested against contracts/fixtures/crypto_vectors.json.

Canonical JSON
    UTF-8, keys sorted, no whitespace, non-ASCII kept as-is. Floats are forbidden
    (Python and JS format them differently); use integers (paise) or strings.

Fingerprint
    hex(HMAC-SHA256(epoch_key, normalize(identifier)))
    normalize: "ACCT|<IFSC upper>|<account no, spaces removed>"
               "VPA|<vpa lower>"
               "DEV|<device id lower>"

Merkle (RFC 6962 style, domain-separated)
    leaf = SHA256(0x00 || canonical_json(item))
    node = SHA256(0x01 || left || right)
    odd node at a level is promoted unchanged (no duplication; avoids CVE-2012-2459).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any, Literal

IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
VPA_RE = re.compile(r"^[a-z0-9._-]{2,256}@[a-z][a-z0-9]{1,63}$")


# ---------------------------------------------------------------- canonical JSON


def _reject_floats(obj: Any) -> None:
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return
    if isinstance(obj, float):
        raise TypeError("floats are not allowed in canonical JSON; use integer paise or strings")
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str) or not k.isascii():
                # ASCII keys keep Python (code point) and JS (UTF-16) key sorting identical.
                raise TypeError("canonical JSON keys must be ASCII strings")
            _reject_floats(v)
        return
    if isinstance(obj, (list, tuple)):
        for v in obj:
            _reject_floats(v)
        return
    raise TypeError(f"unsupported type in canonical JSON: {type(obj).__name__}")


def to_hashable(obj: Any) -> Any:
    """Prepare a JSON-like value for hashing: floats -> fixed 6-decimal strings.

    Use for evidence items (tool outputs contain similarity, velocity, share). TS mirror
    uses ``x.toFixed(6)``. Amounts are integer paise and are unaffected.
    """
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    if isinstance(obj, float):
        # 2.0 becomes 2: JSON.parse in JS cannot tell 2.0 from 2, so both sides must agree.
        return int(obj) if obj.is_integer() else f"{obj:.6f}"
    if isinstance(obj, dict):
        return {k: to_hashable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_hashable(v) for v in obj]
    raise TypeError(f"unsupported type: {type(obj).__name__}")


def canonical_json(obj: Any) -> bytes:
    _reject_floats(obj)
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- fingerprints

IdKind = Literal["account", "vpa", "device"]


def normalize_identifier(kind: IdKind, value: str, ifsc: str | None = None) -> str:
    if kind == "account":
        if ifsc is None:
            raise ValueError("account fingerprints need an IFSC")
        ifsc_n = ifsc.strip().upper()
        if not IFSC_RE.match(ifsc_n):
            raise ValueError(f"bad IFSC: {ifsc!r}")
        acct = re.sub(r"\s+", "", value)
        if not acct.isdigit() or not 6 <= len(acct) <= 18:
            raise ValueError("account number must be 6-18 digits")
        return f"ACCT|{ifsc_n}|{acct}"
    if kind == "vpa":
        v = value.strip().lower()
        if not VPA_RE.match(v):
            raise ValueError(f"bad VPA: {value!r}")
        return f"VPA|{v}"
    if kind == "device":
        d = value.strip().lower()
        if not d:
            raise ValueError("empty device id")
        return f"DEV|{d}"
    raise ValueError(f"unknown identifier kind: {kind}")


def fingerprint(key: bytes, kind: IdKind, value: str, ifsc: str | None = None) -> str:
    if len(key) < 32:
        raise ValueError("HMAC key must be at least 32 bytes")
    msg = normalize_identifier(kind, value, ifsc).encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------- Merkle


def merkle_leaf(item: Any) -> bytes:
    return hashlib.sha256(b"\x00" + canonical_json(item)).digest()


def _node(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + left + right).digest()


def _levels(leaves: list[bytes]) -> list[list[bytes]]:
    if not leaves:
        raise ValueError("Merkle tree needs at least one leaf")
    levels = [leaves]
    while len(levels[-1]) > 1:
        cur = levels[-1]
        nxt = [_node(cur[i], cur[i + 1]) for i in range(0, len(cur) - 1, 2)]
        if len(cur) % 2 == 1:
            nxt.append(cur[-1])
        levels.append(nxt)
    return levels


def merkle_root(items: list[Any]) -> str:
    return _levels([merkle_leaf(i) for i in items])[-1][0].hex()


ProofStep = dict[str, str]  # {"side": "L" | "R", "hash": hex}


def merkle_proof(items: list[Any], index: int) -> list[ProofStep]:
    levels = _levels([merkle_leaf(i) for i in items])
    if not 0 <= index < len(items):
        raise IndexError("leaf index out of range")
    proof: list[ProofStep] = []
    idx = index
    for level in levels[:-1]:
        sibling = idx ^ 1
        if sibling < len(level):
            proof.append({"side": "L" if sibling < idx else "R", "hash": level[sibling].hex()})
        idx //= 2
    return proof


def verify_merkle_proof(item: Any, proof: list[ProofStep], root_hex: str) -> bool:
    h = merkle_leaf(item)
    for step in proof:
        sib = bytes.fromhex(step["hash"])
        h = _node(sib, h) if step["side"] == "L" else _node(h, sib)
    return hmac.compare_digest(h.hex(), root_hex)
