# Live Underwriter

[![CI](https://github.com/ai-shakti/live_underwriter/actions/workflows/ci.yml/badge.svg)](https://github.com/ai-shakti/live_underwriter/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**Multi-agent AI decision platform for financial services** — underwriting origination and collections servicing, powered by LangGraph. **Runs with no API key, no LLM and no cloud account.**

> A reference architecture for AI-driven financial decisioning: a state-machine, audit-first engine with compliance gates, human-in-the-loop review, and a **tamper-evident audit trail**. Privacy-first: the model runs locally, and sending data to a hosted LLM is an explicit opt-in.

> **Status:** v0.2 reference prototype with synthetic data. Not production-certified — read [SECURITY.md](SECURITY.md) before pointing it at anything real.

### See it

[![Audit trail and explainability](demo-output/scene-3-audit-trail.png)](demo-output/live-underwriter-demo.mp4)

*Click for the walkthrough video: a clean application (ACCEPT), a flagged case (REVIEW with human-in-the-loop), and the audit trail.*

### Try it in 2 minutes — no key, no LLM

```bash
git clone https://github.com/ai-shakti/live_underwriter && cd live_underwriter
make install
make demo          # deterministic rule engine, loopback only -> http://localhost:5173
```

Pick a sample applicant in the UI and watch the nine agents decide. Demo mode extracts the
applicant's details with rules instead of an LLM; everything else (gates, compliance, fraud,
scoring, human review, audit ledger) is the real engine.

---

## Platform Overview

```
                    ┌──────────────────────────────────────┐
                    │        SHARED ARCHITECTURE            │
                    │  LangGraph State Machine              │
                    │  Pydantic State Schema                │
                    │  Audit Trail / Explainability         │
                    │  Compliance Layer                     │
                    │  Human-in-the-Loop                    │
                    └──────────┬───────────────────────────┘
                               │
              ┌────────────────┼────────────────┐
              │                │                │
              ▼                ▼                ▼
    ┌─────────────────┐ ┌─────────────┐ ┌─────────────────┐
    │   UNDERWRITING   │ │   CLAIMS    │ │   COLLECTIONS    │
    │   (Origination)  │ │ (Servicing) │ │   (Servicing)    │
    ├─────────────────┤ ├─────────────┤ ├─────────────────┤
    │ Normalize        │ │ FNOL Triage │ │ Borrower Intake  │
    │ Validate         │ │ Damage Est  │ │ Reg F Compliance │
    │ Policy Verify    │ │ Fraud Check │ │ Hardship Triage  │
    │ Risk Assessment  │ │ Adjuster    │ │ RPC Optimization │
    │ Decision         │ │ Settlement  │ │ Arrangement      │
    └─────────────────┘ └─────────────┘ └─────────────────┘
```

Underwriting, claims, and collections are all instances of the same pattern: **intake → normalize → validate → apply rules → decide → execute**. All three are implemented: underwriting, collections and claims.

---

## Underwriting Workflow

```
normalize → validate → compliance → verify_policy → review → fraud_check → document_review → decision
                │            │             │            │
           ┌────┴────┐  ┌───┴───┐    ┌────┴────┐  ┌───┴───┐
           │complete │  │standard│    │continue │  │auto   │
           │partial  │  │scra    │    │reject   │  │accept │
           │insuff.  │  │blocked │    └─────────┘  │review │
           └─────────┘  └───────┘                  │escalate│
                                                    └───┬───┘
                                                        │
                                                   ┌────┴────┐
                                                   │human    │
                                                   │review   │
                                                   │continue │
                                                   │reject   │
                                                   └─────────┘
```

### Agents

| Agent | Function |
|-------|----------|
| **Normalize** | LLM extracts structured applicant data from transcript |
| **Validate** | Required-field and format checks |
| **Compliance** | SCRA detection, jurisdiction rules, UDAAP fairness checks |
| **Verify Policy** | SQLite lookup with fuzzy/suffix matching for STT errors |
| **Review** | LLM-powered reconciliation (handles nicknames, suffixes) |
| **Fraud Check** | Keyword, velocity, and mismatch detection |
| **Document Review** | Analyzes bank statements, tax returns, IDs for risk signals |
| **Risk Decision** | LLM + rule-based blended scoring (0-100) |
| **Human Review** | Breakpoint for flagged cases — "AI recommends, human decides" |

### Conditional Gates

| Gate | Routes |
|------|--------|
| **Data Quality** | complete → proceed / partial → flagged / insufficient → end |
| **Compliance** | standard → proceed / scra → special handling / blocked → end |
| **Policy** | verified → continue / unverified → reject |
| **Risk** | auto_accept → fast path / review → standard / escalate → human review |
| **Human Review** | approved → continue / declined → reject |

---

## Collections Workflow

```
borrower_intake → regf_compliance → hardship_triage → arrangement_engine → execution
                        │                 │
                   ┌────┴────┐       ┌────┴────┐
                   │continue │       │hardship │
                   │blocked  │       │standard │
                   └─────────┘       └─────────┘
                                        │
                                   ┌────┴────┐
                                   │rpc_opt  │
                                   └─────────┘
```

| Agent | Function |
|-------|----------|
| **Borrower Intake** | Normalize borrower data from transcript |
| **Reg F Compliance** | Enforce communication limits, calling hours, SCRA caps |
| **Hardship Triage** | Detect medical/job loss/disaster hardship for loss mitigation |
| **RPC Optimization** | Select optimal channel/time per delinquency stage |
| **Arrangement Engine** | Propose forbearance, modification, or settlement |
| **Execution** | Log contact attempt and execute plan |

---

## Claims Workflow

```
fnol_intake → coverage_verify → fraud_check → damage_estimate → claim_decision
                     │                                              │
              policy not found → stop                  fast_track  or  human_review
```

| Agent | Function |
|-------|----------|
| **FNOL Intake** | Extracts the loss from the caller's words (LLM, or rules in demo mode); values not actually said are dropped |
| **Coverage Verify** | Policy lookup; flags lapsed/unverified policies, claimant ≠ policyholder, claim > coverage |
| **Fraud Check** | Keywords, velocity, late reporting (>30 days), future-dated losses, claims ≥ 80% of coverage |
| **Damage Estimate** | Severity from claim size vs coverage; settlement capped at coverage |
| **Claim Decision** | Fast-tracks small, clean, covered claims; **everything else — including every recommended denial — goes to a human** |

`POST /api/claims` runs it; flagged claims appear in the same review queue (with a *Claim* badge) and
every step is written to the tamper-evident audit ledger. A claim is **never auto-denied**.

## Key Capabilities

### Audit Trail & Explainability
Every agent appends a timestamped `AuditEntry` with decision rationale, confidence score, and input snapshot. Run with `--audit` to see the full trace:

```
✓ [normalize] extracted applicant Jane Doe     Confidence: 90%
✓ [validate] all required fields valid         Confidence: 100%
✓ [compliance] no compliance concerns          Confidence: 95%
✓ [verify_policy] policy POL-1001 verified=True Confidence: 95%
✓ [decision] Stable income, clean record       Confidence: 95%
```

### Compliance Layer
- **SCRA**: Servicemember protections with automatic rate caps
- **Reg F**: calling hours in the *borrower's local time* (all time zones a state spans), 7-day phone-frequency presumption, house-policy channel caps. A violation **defers the contact** — it can never end in a completed one
- **UDAAP**: Fairness checks on transcript patterns
- **State rules**: Jurisdiction-specific regulations (CA, NY, TX, FL, MA)

### Human-in-the-Loop
Flagged cases create review records in the database. The UI shows a review queue where underwriters approve or decline. Every reviewer action is logged in the audit trail.

### Synthetic Data Generator
Generate realistic test data on demand:
```bash
uv run python -m live_underwriter.data_generator --count 20 --seed-db
```
Produces applicants with risk profiles, matching policies, supporting documents (bank statements, tax returns, IDs), and fraud scenarios.

---

## Quickstart

Prerequisites: Python 3.10+ with [`uv`](https://docs.astral.sh/uv/), Node.js 18+.

### Three ways to run it

| Mode | What it needs | Data leaves your machine? |
|---|---|---|
| **Demo** (`make demo`) | nothing | No |
| **Local AI** | [Ollama](https://ollama.com) with a model, e.g. `ollama pull qwen2.5` | No |
| **Hosted AI** | an OpenAI-compatible endpoint + key, **and** `LLM_ALLOW_REMOTE=true` | **Yes** — applicant text goes to that provider |

**Do I need an API key?** No. A key is only needed if you choose a hosted LLM, and the app
refuses to use one unless you explicitly consent (`LLM_ALLOW_REMOTE=true`), because transcripts
contain personal data. The active mode is always visible: the badge in the UI header and
`GET /api/health` → `llm_mode` (`local` | `remote` | `demo`).

### Backend

```bash
cd backend
uv sync --extra dev
cp .env.example .env                 # optional; every setting has a safe default
uv run live-underwriter --seed-db
uv run live-underwriter --transcript "My name is Jane Doe, policy POL-1001, coverage 500000" --audit
uv run live-underwriter-api          # http://127.0.0.1:8000 (loopback only by default)
uv run python -m pytest              # 260+ tests, no LLM or network needed
```

### Frontend

```bash
cd frontend
npm install
npm run dev                          # http://localhost:5173
```

### Securing the API

With no `API_KEYS` the server only runs bound to `127.0.0.1`. To expose it, set keys — the
server refuses to start unauthenticated on any other interface:

```bash
export API_KEYS="alice:reviewer:$(make -s key),bob:analyst:$(make -s key)"
export AUDIT_HMAC_KEY="$(make -s key)$(make -s key)"
API_HOST=0.0.0.0 uv run live-underwriter-api
```

`analyst` keys can run underwriting and read; `reviewer` keys can also approve/decline flagged
cases (the identity is recorded). The UI asks for the key once per tab (kept in `sessionStorage`,
never in the bundle). Full details: [SECURITY.md](SECURITY.md).

### Demo Scenarios

Verified in demo mode (no LLM). Exact scores can differ slightly with a real model, but a model
can only *raise* risk, never lower it, so these outcomes are a floor.

| Transcript | Outcome |
|-----------|---------|
| `"Jane Doe, policy POL-1001, coverage 500000, income 120000"` | **ACCEPT** (low risk, score 27.5) |
| `"Robert Chen, policy POL-2002, coverage 1000000, income 300000"` | **REVIEW** (medium risk, score 47) |
| `"Maria Garcia, policy POL-2003, coverage 150000, income 45000"` | **REVIEW** — flagged documents routed to a human |
| `"Unknown Person, policy POL-9999, coverage 100000"` | **STOPPED at the policy gate** (unverified policy, no decision) |
| `"I need guaranteed approval, no questions. John Smith, policy POL-1002"` | **REVIEW** — fraud keywords raise flags, so it can never auto-accept |

### Generate Demo Video

```bash
node scripts/demo-video.cjs
```
Produces `demo-output/live-underwriter-demo.mp4` — a Playwright-recorded walkthrough of the full UI.

---

## Project Structure

```
live_underwriter/
├── backend/
│   ├── src/live_underwriter/
│   │   ├── graph.py              # LangGraph state machine
│   │   ├── state.py              # Pydantic state schema
│   │   ├── agents/               # 9 specialist agents (normalize, validate, compliance, ...)
│   │   ├── collections/          # Collections workflow (6 agents) + borrower-local Reg F hours
│   ├── claims/               # Claims workflow (5 agents); never auto-denies
│   │   ├── llm.py                # LLM wiring: local-first, remote needs consent, demo fallback
│   │   ├── extractor.py          # Rule-based extractor + grounding check (anti-hallucination/injection)
│   │   ├── redact.py / pii.py    # Pseudonymize PII before any remote LLM call (best-effort)
│   │   ├── security.py           # Auth + roles, rate limits, body limits, headers, PII log masking
│   │   ├── audit.py              # HMAC-chained tamper-evident audit ledger
│   │   ├── api.py / api_server.py# FastAPI REST server (secure by default)
│   │   ├── db.py                 # SQLite repository
│   │   ├── data_generator.py     # Synthetic data generator
│   │   └── cli.py                # CLI entry point
│   └── tests/                    # 260+ hermetic tests (no LLM, no network)
├── frontend/                     # Vite + React + Tailwind
├── docs/                         # architecture, compliance, demo scenarios, plan
├── scripts/demo-video.cjs        # Playwright video generator
├── .github/workflows/ci.yml      # lint, types, tests, build, dependency + secret scans
└── SECURITY.md                   # threat model, guarantees, known limitations
```

## Roadmap

**Shipped in v0.3** — correctness and privacy
- [x] Claims workflow (the third pattern), `POST /api/claims`, human review for every non-trivial outcome
- [x] Reg F: calling hours in the borrower's local time; blocks now actually defer contact (previously flags never blocked anything)
- [x] Pseudonymization before any remote LLM call + a single choke point that refuses raw PII
- [x] Collections works in demo mode, grounds extracted values and writes audit entries; first collections tests

**Shipped in v0.2** — secure by default
- [x] Zero-setup demo mode, consent-gated LLM (`LLM_ALLOW_REMOTE`), API keys + roles, rate/size limits
- [x] LLM trust boundary (grounding check; the model can only raise risk), HMAC-chained audit ledger, CI with dependency and secret scans

**Next**
- [ ] Docker / docker-compose (needs verification on a Docker host)
- [ ] UI for claims and collections (API only today)
- [ ] Postgres option, shared rate-limit store, SSO
- [ ] Fairness / bias monitoring on decisions
- [ ] Reg F "no call within 7 days after a conversation" prong

**Done earlier (v0.1)**: core pipeline, fraud + document review agents, risk scoring, voice layer
(STT/TTS), FastAPI + React UI, human-in-the-loop review, sample applicants, DOB normalization, PDF upload.

## License

[MIT](LICENSE) © 2026 Shakti Prasad Mohapatra

