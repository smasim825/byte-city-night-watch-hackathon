"""Part 1: FastAPI Entrypoint — GET /health and POST /decide."""

from __future__ import annotations

import json
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.bank_engine import BankEngine
from app.rule_compiler import RuleCompiler
from app.sequencer import SessionSequencer
from app.validator import validate_event

load_dotenv()

app = FastAPI(title="Night Watch — Byte City Bank Rule Engine", version="1.0.0")

compiler = RuleCompiler()
bank_engine = BankEngine(compiler=compiler)
sequencer = SessionSequencer(processor=bank_engine.process_event)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request) -> JSONResponse:
    # 1. Parse raw JSON body (400 MALFORMED_JSON if invalid or not a JSON object)
    raw_bytes = await request.body()
    try:
        payload = json.loads(raw_bytes)
    except (ValueError, UnicodeDecodeError):
        return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})

    if not isinstance(payload, dict):
        return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})

    # 2. Strict request validation (400 errors; never mutates state or consumes seq)
    validation_err = validate_event(payload, sequencer.sessions)
    if validation_err is not None:
        status_code, err_body = validation_err
        return JSONResponse(status_code=status_code, content=err_body)

    # 3. Ordered, idempotent, concurrency-safe execution
    status_code, resp_body = await sequencer.handle_event(payload)
    return JSONResponse(status_code=status_code, content=resp_body)
