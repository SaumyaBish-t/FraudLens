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

## Run the demo (D2)

Three processes. Start them in this order, each in its own terminal, from the repo root.

1. Ledger gateway (mock ledger, port 7070):

```powershell
cd ledger; npm run gateway
```

2. FraudLens API (port 8000; it detects the gateway at start-up):

```powershell
uv run fraudlens serve
```

3. Analyst UI (port 5173), then open http://localhost:5173:

```powershell
cd ui; npm install; npm run dev
```

**Demo path:**
1. As **Bank B**, open the `demo` alert. The copilot investigates and auto-signals Co-op Bank.
2. Click **Request partial holds**.
3. Switch to **Co-op Bank** → **Hold requests** and **Acknowledge**.
4. Tick **Inject a wrong number** on a case to show the verifier catching it.

### Presenting (offline, instant)

The repo ships a recorded cache of the demo's model calls (`demo/replay_cache/`). On demo day:

```powershell
cd ledger; npm run gateway:reset; npm run gateway
```

```powershell
uv run fraudlens serve --replay
```

```powershell
cd ui; npm run dev
```

In replay mode every model answer comes from the cache: no network, under a second per investigation. Follow the demo order (Bank B first, then Co-op Bank) so prompts match the recording. If an answer is missing from the cache, the deterministic template narrative is used. To re-record after changing prompts, tools or data:

```powershell
uv run fraudlens record-demo
```

That needs live keys in `.env`. The full flow covers request, acknowledge (the holding bank holds min(requested, balance)), dual release and the per-case ledger timeline on the case view.

The model narrative uses NIM or Cloudflare from `.env`. For reasoning models such as `gpt-oss`, set `LLM_REASONING_EFFORT=low` and `LLM_MAX_TOKENS=4096`, otherwise answers can come back empty and the deterministic template narrative is used instead. Nemotron on NIM sometimes spends its whole token budget thinking on a long narrator prompt (seen at 16k tokens) and returns nothing; that run falls back to the template. `NIM_THINKING=off` is fast but its narratives usually fail the placeholder schema, so it is off by default. For a fast, offline demo, run once with `DEMO_MODE=record`, then use `DEMO_MODE=replay`.

## Run on real Fabric (D4)

Needs Docker Desktop. One container runs Microfab (Fabric 2.5: orderer and one peer per org, 7 orgs, channel `fraudlens`). A second container runs the chaincode as a service.

```powershell
cd ledger; npm run fabric:up; npm run fabric:deploy
```

```powershell
cd ledger; npm run gateway:fabric
```

Then start the API and UI as usual. They talk to the same gateway REST API on port 7070, so nothing else changes. Check it with the integration test (case, private signal, hold with state-based endorsement, dual release):

```powershell
cd ledger; $env:FABRIC_IT="1"; npm run test:fabric
```

Notes:
- `fabric:deploy` again after changing chaincode or shared engine code. It bundles with esbuild and bumps the sequence.
- `fabric:down` removes the containers, which wipes all ledger state.
- Org admin identities land in `ledger/network/_cfg/`, which is gitignored.
- On Fabric the clock is real: `X-Mock-Now` is refused and the keeper runs every 15 s.
- The mock gateway (`npm run gateway`) stays the default and the fallback.

## Evals

```powershell
uv run fraudlens eval
```

This runs offline in a few seconds and writes `evals/reports/latest.md` (committed) and `latest.json` (gitignored). It covers:
- triage against the status quo;
- ablations: no RAG, no graph tools, no SignalShare;
- typology precision and recall;
- retrieval recall@k;
- verifier fault-injection catch rate;
- a 20-payload prompt-injection red team;
- money still in place when each bank first looks, with vs without SignalShare;
- partial holds vs full freezes;
- latency and tokens.

Add `--redteam-model` to run the red team with the live model narrative. Answers are kept in `evals/cache/redteam/`, so reruns replay them.

## CLI (D1/D2)

Generate the synthetic, bank-partitioned world (about 5 s; writes `data/rs5_8cr/`):

```powershell
uv run fraudlens generate
```

The command prints the three story alert IDs. To investigate one (plan, tools, risk score, verified narrative, recommended action):

```powershell
uv run fraudlens investigate ALERT-0072
```

- With NIM or Cloudflare keys in `.env`, the model plans; without them, the default plan runs.
- `DEMO_MODE=record` fills `demo/replay_cache/`. `DEMO_MODE=replay` then runs fully offline.
- `--template` uses the deterministic narrative, `--fault` plants a wrong number for the verifier, `--json` prints the full result.

Start the mock ledger gateway (REST + SSE on port 7070, state in `data/mock_ledger.json`):

```powershell
cd ledger; npm run gateway
```

## Checks (run before every push)

```powershell
uv run pytest
```

```powershell
cd ledger; npm test; npm run typecheck
```

```powershell
cd ui; npm run typecheck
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
ui/                   React + Vite + Cytoscape; style: docs/ui-style.md (P3 shell, P1 graph, P2 narrative)
evals/ demo/ docs/ scripts/ tests/
```

## Owners

| Track | Person | Starts with |
|---|---|---|
| P1 Data & scoring | _tbd_ | `fraudlens/datagen`, then `fanout_check`, `dormant_inflow_check`, `trace_funds` |
| P2 Agent & evals | _tbd_ | `fraudlens/agent/llm_port.py` (NIM + Cloudflare + replay), agent loop on stub tools |
| P3 Ledger & app shell | _tbd_ | `ledger/chaincode` + MockLedger against `contracts/state_machine.json` |
