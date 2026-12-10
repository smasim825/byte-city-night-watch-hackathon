# Night Watch: real-time fraud rule engine (Byte City AI Hackathon, Mission 01)

RUET CSE Fest 2K27, online preliminary, 10 December 2026. One HTTPS service that receives every event of many
simulated banking nights, puts each night back in order, keeps balances, holds and freezes, turns fraud rules
spoken in English into exact rules, and returns the one correct JSON answer for every event.

- `GET /health` -> `{"status":"ok"}`
- `POST /decide` -> one JSON answer per event (decision, reason_codes, matched_rules, actions, balance_after, facts,
  explanation), or `400`/`409` with `{"error": CODE}`

## Architecture

![Night Watch Architecture](docs/architecture.jpg)

```mermaid
flowchart LR
    C["Grader / Client"] -->|"POST /decide (8s limit)"| V["Validator (400)"]
    V --> S["Sequencer (per-session lock, 1500ms gap buffer, 409)"]
    S -->|"SESSION_START / RULES_UPDATE -> instant ACK"| RS["RuleSlot (bg compile: Parser + Gemini + Checker)"]
    S -->|"Money / Non-money events"| B["Bank Engine (7-step pipeline)"]
    RS --> B
    B --> F["Facts Engine (8 built-in + 49 f.*)"]
    F --> E["Rule Evaluator (priority + stop)"]
    E --> L["Ledger & Response"]
```

## API Endpoints & Example Calls

### `GET /health`
```bash
curl https://byte-city-night-watch-hackathon.onrender.com/health
# {"status":"ok"}
```

### `POST /decide`
```bash
curl -X POST https://byte-city-night-watch-hackathon.onrender.com/decide \
  -H "Content-Type: application/json" \
  -d '{
    "session_id": "S-014",
    "seq": 1,
    "type": "SESSION_START",
    "ts": "2026-12-10T22:30:00+06:00",
    "received_at": "2026-12-10T22:30:00+06:00",
    "config": { "...": "..." }
  }'
```

## How it works

| File | What it does |
|---|---|
| `app/main.py` | FastAPI app. Reads the raw body (`MALFORMED_JSON` for non-JSON, NaN/Infinity or non-objects), validates, hands the event to the sequencer. Token-protected, read-only `/debug/stats` and `/debug/models` for the team's own checks. |
| `app/validator.py` | Strict request validation: `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT`. An invalid event changes nothing and does not take its seq's turn. |
| `app/sequencer.py` | One state per `session_id`. Processes events strictly in `seq` order: holds back early events, gives up a missing seq after `gap_timeout_ms`, answers duplicates with the stored first answer, `409 PAYLOAD_MISMATCH` for a changed payload, `409 STALE_SEQ` for a late copy of a given-up seq. One lock per night, so a rush of requests for one account is applied one at a time. |
| `app/bank_engine.py` | The decision pipeline: money in, frozen account, funds, rule engine, hold capacity per Dhaka hour, freeze, apply. Analyst verdicts (release, capture, INTERNAL credit, confirmed-fraud payees). Rulesets are acknowledged at once and compiled in the background; a money event waits a few seconds for the compile and always answers inside the 8 s limit. |
| `app/facts_engine.py` | Built-in facts (`account.balance`, `txn.hour`, ...) and all 49 features of the keyword table, computed from the night's history with the exact windows, keys and "current event counts" rules. |
| `app/rule_evaluator.py` | Evaluates compiled conditions: `all`/`any`/`not`, the 11 operators, strict JSON types, missing facts, NFC + lower-case `contains_any`, priority then id ordering, `stop`, default decision. |
| `app/rule_compiler.py` | English rule text -> compiled rule. Candidates come from a deterministic parser and from Gemini (small batches, several models, hedged requests, back-off on rate limits). Every candidate is checked against the text (numbers, quoted values, outcome words, known keywords only) before use; two agreeing sources win. If nothing passes, the rule never matches rather than guessing. |
| `app/rule_parser.py` | The deterministic parser for the desk's phrasing conventions (Rule Language §1.7), also used as the fallback when no LLM answer is available. |
| `app/schema.py`, `app/models.py`, `app/constants.py` | Field schema per event type (unlisted fields are ignored), data classes, keyword table and enums. |

State is kept in memory, so the service must run as exactly one process (one worker).

## Setup

Python 3.12.

```bash
pip install -r requirements.txt
export GEMINI_API_KEY=...            # optional: without a key the deterministic parser compiles the rules
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

Docker (this is how it is deployed on Render):

```bash
docker build -t nightwatch .
docker run -p 8000:8000 -e GEMINI_API_KEY=... nightwatch
```

Environment variables (all optional):

| Variable | Meaning |
|---|---|
| `GEMINI_API_KEY`, `GEMINI_API_KEYS` (comma list), `GEMINI_API_KEY_1`..`_9`, `GOOGLE_API_KEY` | Gemini API keys; requests are spread over all of them |
| `GEMINI_MODELS` | Comma list of Gemini models to use instead of the built-in pool |
| `GEMINI_CALL_TIMEOUT` (12), `LLM_HEDGE_SECONDS` (5), `LLM_BATCH` (3), `LLM_MAX_ROUNDS` (3), `COMPILE_BUDGET_SECONDS` (40), `GEMINI_THINKING` | LLM call tuning |
| `MONEY_WAIT_SECONDS` (4.0) | How long a money event waits for a ruleset that is still compiling |
| `RENDER_EXTERNAL_URL` or `KEEPALIVE_URL` | Public URL the service pings every 4 minutes so free hosting does not sleep |

## Tests

```bash
python -m pytest tests/test_night_0.py          # the organisers' Night 0 and per-dimension suites
python tests/nw/selfcheck.py                    # the independent oracle reproduces Night 0 exactly
python tests/nw/run.py                          # 24 scripted nights scored per rubric dimension (engine only)
python tests/nw/run.py --real-compiler          # same, with the service's own English compiler
python tests/nw/check_compiler.py               # compiler alone, rule by rule
python tests/nw/fuzz.py --nights 400            # random nights and rulesets: engine vs oracle, field by field
python tests/nw/fuzz.py --ooo --nights 100      # same with out-of-order waves, rushes, drops, late copies
```

`tests/nw/oracle.py` is a reference engine written only from the two problem PDFs. The runners compare every graded
field (status, decision, reason_codes, matched_rules, actions, balance_after, every fact) with it.

### Verification Summary

*Note: Figures below come from our own test logs against our independent reference model (`tests/nw/oracle.py`); the Consequences/Taka dimension (12 marks) is not simulated.*

| Suite | Scope | Result | Notes |
|---|---|---|---|
| **Hand-built adversarial nights** | 23 nights + health check, **5,189 checks** | **All pass** | Verified on commit `66733b6` across 8 of 9 scoring dimensions (official Night 0 + 22 custom nights, including 11 trap nights) |
| **Differential fuzzing** | **3,000+ random nights**, **1.8M+ checks** | **0 mismatches** | Compared service responses field-by-field against our independent reference model |
| **Fuzzed out-of-order / messy delivery** | ~500 nights (waves up to 60, drops, duplicates, late copies) | **0 mismatches** | Verified gap-timeout, idempotency, and `STALE_SEQ` handling |
| **Live API on Render (Postman/Newman)** | **664 requests**, **3,647 assertions** | **0 failed** | Executed on commit `baaddfe` against the deployed Render HTTPS endpoint |
| **English rule compiler** | 100+ rule sentences | **35/36** judge-style rules exact, **0 wrong** | Evaluated with Gemini + deterministic parser cross-checking |
| **Input validation & unit suites** | 58 extra validation cases + 7 unit suites | **All pass** | Covers `400`/`409` status & error codes |

**5,189 checks breakdown across the 8 simulated scoring dimensions:**
Facts & features (`2,392`) · Rule engine (`475`) · Concurrency (`825`) · Out-of-order handling (`224`) · Ledger (`679`) · Idempotency (`80`) · Validation (`288`) · Isolation (`170`).

## Deployment (Render + Docker + UptimeRobot)

- **Live Base URL:** `https://byte-city-night-watch-hackathon.onrender.com`
- **Health Check:** `GET /health` -> `{"status":"ok"}`
- **How it is deployed:**
  1. Hosted on **Render** as a **Docker** Web Service (`--workers 1` enforced in `Dockerfile` so per-session in-memory state stays consistent).
  2. Environment variables configured on Render: `LLM_PROVIDER=gemini`, `GEMINI_API_KEY` (+ `GEMINI_API_KEY_1`, `GEMINI_API_KEY_2` for multi-key rotation), `GEMINI_THINKING=off`.
  3. **Keep-Alive (UptimeRobot):** Configured an UptimeRobot HTTP monitor pinging `GET /health` every **5 minutes** (alongside the built-in `KEEPALIVE_URL` pinger) so the free-tier container stays warm and awake throughout the evaluation window.

## Tech Stack

- **Language & Runtime:** Python 3.12 (`python:3.12-slim`)
- **Web Framework:** FastAPI `0.115.6`
- **ASGI Server:** Uvicorn (`uvicorn[standard]==0.34.0`, single-worker `--workers 1` for in-memory consistency)
- **Async & Concurrency:** Python `asyncio` (`asyncio.Lock` per session, `loop.call_later` gap timers, `asyncio.gather` hedged LLM calls)
- **HTTP Client (LLM & Testing):** `httpx==0.28.1` (async connection pooling & in-process ASGI testing)
- **Rule Compilation (Hybrid):**
  - Custom deterministic English-to-AST parser (`app/rule_parser.py`)
  - Google Gemini REST API (`gemini-3.6-flash`, `gemini-3-flash-preview`, `gemini-3.5-flash`, `gemini-3.5-flash-lite`, `gemini-flash-lite-latest`) with multi-key / multi-model failover, hedging, and consensus verification (`app/rule_compiler.py`)
- **State & Storage:** Pure in-memory per-session state (`dataclasses`) — zero external DB latency, strict session isolation
- **Configuration:** `python-dotenv==1.0.1`
- **Testing & Verification:** `pytest==8.3.4` + custom 12-night adversarial test harness, differential fuzzer, & independent PDF-spec oracle (`tests/nw/`)
- **Containerization & Deployment:** Docker (`Dockerfile`) on Render (HTTPS, single instance) + UptimeRobot

## AI tools used

- **In the service:** Google Gemini API translates each English rule text into the rule language at compile time.
  Default model pool: `gemini-3.6-flash`, `gemini-3-flash-preview`, `gemini-3.5-flash`, `gemini-3.5-flash-lite`,
  `gemini-flash-lite-latest` (plus `GEMINI_MODEL` / `GEMINI_MODELS` if set). Decisions themselves are made by the
  deterministic engine, never by the LLM.
- **AI coding assistants used to build and test it:** Google Antigravity (Gemini) for API architecture, Postman collections, deployment/verification, and rule testing; Claude Code (Anthropic) for code, tests, and reviews.

## Credits

Open-source libraries (from `requirements.txt`): FastAPI (MIT) with Starlette (BSD-3-Clause) and Pydantic (MIT);
Uvicorn with its `[standard]` extras (BSD-3-Clause); HTTPX (BSD-3-Clause); python-dotenv (BSD-3-Clause); pytest
(MIT). Problem statement, rule language and Night 0 data: RUET CSE Fest 2K27 organisers.
