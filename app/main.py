"""FastAPI entrypoint: GET /health and POST /decide (plus token-protected /debug/* for the team's own tests)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Any

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

from app.bank_engine import BankEngine  # noqa: E402
from app.rule_compiler import RuleCompiler, canon_condition  # noqa: E402
from app.sequencer import SessionSequencer  # noqa: E402
from app.validator import validate_event  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nightwatch")

compiler = RuleCompiler()
bank_engine = BankEngine(compiler=compiler)
sequencer = SessionSequencer(processor=bank_engine.process_event)

# sha256 of the team's debug token (the token itself is not in the repo).
_DEBUG_TOKEN_SHA256 = "28c5b075bce0218701f2657d98811d886b518fc269b8ffe019908e18c3536615"


async def _keep_awake() -> None:
    """Free hosting sleeps after ~15 idle minutes and a cold start takes longer than the grader's 8 s.
    Ping our own public URL every 4 minutes for the whole 48-hour evaluation."""
    url = os.getenv("KEEPALIVE_URL") or os.getenv("RENDER_EXTERNAL_URL") or ""
    if not url:
        return
    import httpx

    async with httpx.AsyncClient(timeout=20) as client:
        while True:
            await asyncio.sleep(240)
            try:
                await client.get(url.rstrip("/") + "/health")
            except Exception as exc:  # noqa: BLE001
                log.warning("keep-awake ping failed: %s", type(exc).__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    task = asyncio.create_task(_keep_awake())
    log.info("Night Watch up: %d Gemini key(s), models %s", len(compiler.llm.keys), compiler.llm.models)
    yield
    task.cancel()


app = FastAPI(title="Night Watch - Byte City Bank Rule Engine", version="2.0.0", lifespan=lifespan)


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request) -> JSONResponse:
    sequencer.intake += 1
    request.state.arrived_at = asyncio.get_running_loop().time()  # money waits and gap timeouts count from here
    try:
        return await _decide(request)
    finally:
        sequencer.intake -= 1 if not getattr(request.state, "entered", False) else 0


async def _decide(request: Request) -> JSONResponse:
    # 1. Parse the raw body (400 MALFORMED_JSON if it is not valid JSON or not a JSON object).
    raw_bytes = await request.body()
    try:
        payload = json.loads(raw_bytes, parse_constant=_reject_constant)  # NaN / Infinity are not JSON
    except (ValueError, UnicodeDecodeError, RecursionError):
        return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})
    if not isinstance(payload, dict):
        return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})

    # 2. Strict request validation (400 errors never change state or take a seq's turn).
    try:
        validation_err = validate_event(payload, sequencer.sessions)
    except Exception:  # noqa: BLE001 - an unexpected shape is an invalid field, never a 500
        log.exception("validator crashed")
        validation_err = (400, {"error": "INVALID_FIELD"})
    if validation_err is not None:
        status_code, err_body = validation_err
        return JSONResponse(status_code=status_code, content=err_body)

    # 3. Ordered, idempotent, concurrency-safe execution.
    sequencer.intake -= 1  # it reaches its session now (arrival is recorded first thing in handle_event)
    request.state.entered = True
    status_code, resp_body = await sequencer.handle_event(payload, arrived_at=request.state.arrived_at)
    return JSONResponse(status_code=status_code, content=resp_body)


# --------------------------------------------------------------------------- team-only debug endpoints
def _authorized(request: Request) -> bool:
    token = request.headers.get("x-debug-token", "")
    return hashlib.sha256(token.encode()).hexdigest() == _DEBUG_TOKEN_SHA256


@app.get("/debug/stats")
async def debug_stats(request: Request) -> JSONResponse:
    if not _authorized(request):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    llm = compiler.llm
    return JSONResponse({
        "commit": os.getenv("RENDER_GIT_COMMIT", "")[:7], "keys": len(llm.keys), "models": llm.models, "dead_models": sorted(llm.dead_models),
        "dead_keys": sorted(llm.dead_keys), "no_thinking": sorted(llm.no_thinking), "stats": llm.stats,
        "cached_rules": len(compiler._cache), "sessions": len(sequencer.sessions), "last_error": llm.last_error,
    })


@app.get("/debug/models")
async def debug_models(request: Request) -> JSONResponse:
    if not _authorized(request):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    try:
        return JSONResponse({"models": await compiler.llm.list_models()})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": type(exc).__name__})


@app.post("/debug/compile")
async def debug_compile(request: Request) -> JSONResponse:
    """Body: {"texts": [...], "fresh": true}. Returns what each text compiled to, how, and every candidate."""
    if not _authorized(request):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    body = await request.json()
    texts = [t for t in body.get("texts", []) if isinstance(t, str)]
    if body.get("fresh"):
        for t in texts:
            compiler._cache.pop(t, None)
    t0 = time.monotonic()
    done = await compiler.compile_texts(texts)
    return JSONResponse({
        "seconds": round(time.monotonic() - t0, 2),
        "results": [{"text": t, "how": done[t].get("how"), "source": done[t].get("source"),
                     "when": canon_condition(done[t]["when"]), "then": done[t]["then"], "stop": done[t]["stop"],
                     "candidates": compiler.trace.get(t, [])} for t in texts],
        "stats": compiler.llm.stats,
    })


@app.post("/debug/config")
async def debug_config(request: Request) -> JSONResponse:
    """Change the LLM setup at run time (until the next restart): {"models": [...], "thinking": "off|low|default",
    "timeout": 9, "max_rounds": 3, "clear_cache": true}."""
    if not _authorized(request):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    body = await request.json()
    llm = compiler.llm
    if isinstance(body.get("models"), list) and body["models"]:
        llm.models = [str(m) for m in body["models"]]
        llm.dead_models.clear()
    if body.get("thinking") in ("off", "low", "default"):
        llm.thinking = body["thinking"]
    if isinstance(body.get("timeout"), (int, float)):
        llm.call_timeout = float(body["timeout"])
    if isinstance(body.get("hedge"), (int, float)):
        llm.hedge_after = float(body["hedge"])
    if isinstance(body.get("batch"), int):
        compiler.batch_size = body["batch"]
    if isinstance(body.get("max_rounds"), int):
        compiler.max_llm_rounds = body["max_rounds"]
    if body.get("clear_cache"):
        compiler._cache.clear()
    if body.get("reset_stats"):
        llm.stats.clear()
    return JSONResponse({"models": llm.models, "thinking": llm.thinking, "timeout": llm.call_timeout,
                         "hedge": llm.hedge_after,
                         "max_rounds": compiler.max_llm_rounds, "batch": compiler.batch_size})
