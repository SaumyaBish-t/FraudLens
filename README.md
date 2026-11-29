# FraudLens

Agentic fraud-investigation copilot with a DRUNIX / Hyperledger Fabric trust layer. Drunix Hackathon (NPCI × Citi), CHL-7007.

- **Plan:** [PLAN.md](PLAN.md) (roles, day-by-day schedule, cut lines)
- **Contracts:** [docs/contracts.md](docs/contracts.md) (frozen on D0; read before writing code)

## Setup

Prerequisites: Python 3.12+, [uv](https://docs.astral.sh/uv/), Node 22+. P3 also needs WSL2 + Docker Desktop for Fabric.

```powershell
uv sync
```

```powershell
cd ledger; npm install
```

```powershell
Copy-Item .env.example .env
```

Fill in `.env` (NIM / Cloudflare keys). Never commit `.env`.

## Checks (run before every push)

```powershell
uv run pytest
```

```powershell
cd ledger; npm test; npm run typecheck
```

## Layout

```
fraudlens/            Python package (P1 + P2)
  contracts/          frozen D0 models + crypto (source of truth)
  datagen/            synthetic data; scenarios/rs5_8cr.yaml        (P1)
  tools/ scoring/ retrieval/                                         (P1)
  agent/ verifier/                                                   (P2)
  api/                FastAPI for the UI                             (P2)
contracts/            language-neutral: state_machine.json, fixtures/ (crypto vectors, golden examples)
ledger/
  shared/             TS mirror of contracts + crypto (used by chaincode, gateway, UI)
  chaincode/          TS chaincode                                   (P3)
  gateway/            REST + WS; MockLedger and FabricLedger         (P3)
  network/            Microfab / test-network config, keeper         (P3)
ui/                   React + Vite + Cytoscape                       (P3 shell, P1 graph, P2 narrative)
evals/ demo/ docs/ scripts/ tests/
```

## Owners

| Track | Person | Starts with |
|---|---|---|
| P1 Data & scoring | _tbd_ | `fraudlens/datagen`, then `fanout_check`, `dormant_inflow_check`, `trace_funds` |
| P2 Agent & evals | _tbd_ | `fraudlens/agent/llm_port.py` (NIM + Cloudflare + replay), agent loop on stub tools |
| P3 Ledger & app shell | _tbd_ | `ledger/chaincode` + MockLedger against `contracts/state_machine.json` |
