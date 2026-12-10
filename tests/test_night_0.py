"""Automated verification suite for Night Watch (Night 0 + edge cases).

Runs directly with `python3 tests/test_night_0.py` (no external packages needed)
or with `pytest`.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.bank_engine import BankEngine
from app.rule_compiler import RuleCompiler
from app.sequencer import SessionSequencer
from app.validator import validate_event


def _make_engine() -> SessionSequencer:
    compiler = RuleCompiler()
    bank = BankEngine(compiler=compiler)
    return SessionSequencer(processor=bank.process_event)


async def _send(seq_engine: SessionSequencer, event: dict) -> tuple[int, dict]:
    err = validate_event(event, seq_engine.sessions)
    if err is not None:
        return err
    return await seq_engine.handle_event(event)


async def test_night_0_exact_match() -> None:
    """Replay Night_Watch_Night_0.json including out-of-order wave [4, 3]."""
    fixture_path = ROOT / "tests" / "fixtures" / "Night_Watch_Night_0.json"
    data = json.loads(fixture_path.read_text(encoding="utf-8"))
    deliveries = data["deliveries"]

    engine = _make_engine()

    # Build lookup by seq
    by_seq = {d["event"]["seq"]: d for d in deliveries}

    # 1. seq 1 (SESSION_START)
    st, body = await _send(engine, by_seq[1]["event"])
    assert st == by_seq[1]["status"] == 200, f"seq 1 status mismatch: {st}"
    assert body == by_seq[1]["body"], f"seq 1 body mismatch: {body}"

    # 2. seq 2 (LOGIN)
    st, body = await _send(engine, by_seq[2]["event"])
    assert st == 200 and body == by_seq[2]["body"], f"seq 2 mismatch: {body}"

    # 3. Out-of-order wave: send seq 4 BEFORE seq 3 (50ms stagger)
    task_4 = asyncio.create_task(_send(engine, by_seq[4]["event"]))
    await asyncio.sleep(0.05)
    task_3 = asyncio.create_task(_send(engine, by_seq[3]["event"]))
    (st3, body3), (st4, body4) = await asyncio.gather(task_3, task_4)
    assert st3 == 200 and body3 == by_seq[3]["body"], f"seq 3 mismatch: {body3}"
    assert st4 == 200 and body4 == by_seq[4]["body"], f"seq 4 mismatch: {body4}"

    # 4. seq 5 (RULES_UPDATE)
    st, body = await _send(engine, by_seq[5]["event"])
    assert st == 200 and body == by_seq[5]["body"], f"seq 5 mismatch: {body}"

    # 5. seq 6 (TRANSFER — money event hitting rule engine)
    st, body = await _send(engine, by_seq[6]["event"])
    exp = by_seq[6]["body"]
    assert st == 200, f"seq 6 status mismatch: {st}"
    for field in ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts"):
        assert body[field] == exp[field], f"seq 6 field '{field}' mismatch:\n  got: {body[field]}\n  exp: {exp[field]}"

    # 6. Duplicate seq 6 returns exact cached response
    st_dup, body_dup = await _send(engine, by_seq[6]["event"])
    assert st_dup == 200 and body_dup == body, "Duplicate seq 6 mismatch"

    # 7. Mutated payload on seq 6 returns 409 PAYLOAD_MISMATCH
    bad_6 = dict(by_seq[6]["event"], amount=99999)
    st_mm, body_mm = await _send(engine, bad_6)
    assert st_mm == 409 and body_mm == {"error": "PAYLOAD_MISMATCH"}, f"Expected PAYLOAD_MISMATCH, got {st_mm} {body_mm}"

    # 8. seq 7 (SESSION_END)
    st, body = await _send(engine, by_seq[7]["event"])
    assert st == 200 and body == by_seq[7]["body"], f"seq 7 mismatch: {body}"

    print("PASS: test_night_0_exact_match")


async def test_gap_timeout_and_stale_seq() -> None:
    """Verify gap_timeout_ms skips a dropped seq and rejects late arrival with 409 STALE_SEQ."""
    engine = _make_engine()
    start_ev = {
        "session_id": "S-GAP",
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": 150,  # short for fast unit test
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}],
            "rules": {"version": "R-0", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
        },
    }
    st, _ = await _send(engine, start_ev)
    assert st == 200

    # Skip seq 2, send seq 3 directly
    ev3 = {
        "session_id": "S-GAP",
        "seq": 3,
        "type": "SESSION_END",
        "ts": "2026-12-10T22:05:00+06:00",
        "received_at": "2026-12-10T22:05:00+06:00",
    }
    st3, body3 = await _send(engine, ev3)
    assert st3 == 200 and body3["decision"] == "ACK"

    # Late copy of dropped seq 2 -> 409 STALE_SEQ
    ev2 = {
        "session_id": "S-GAP",
        "seq": 2,
        "type": "SIM_SWAP",
        "ts": "2026-12-10T22:02:00+06:00",
        "received_at": "2026-12-10T22:06:00+06:00",
        "customer": {
            "id": "C-1",
            "segment": "GENERAL",
            "age_band": "26-35",
            "account_age_days": 100,
            "last_active_days": 1,
            "avg_monthly_out": 5000,
            "home_geo": "Dhaka",
        },
    }
    st2, body2 = await _send(engine, ev2)
    assert st2 == 409 and body2 == {"error": "STALE_SEQ"}, f"Expected STALE_SEQ, got {st2} {body2}"

    print("PASS: test_gap_timeout_and_stale_seq")


async def test_validation_errors() -> None:
    """Verify 400 validation errors do not consume seq or mutate state."""
    engine = _make_engine()
    # UNKNOWN_SESSION
    st, body = await _send(engine, {
        "session_id": "S-NOPE",
        "seq": 2,
        "type": "SESSION_END",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
    })
    assert st == 400 and body == {"error": "UNKNOWN_SESSION"}

    # UNKNOWN_TYPE
    st, body = await _send(engine, {
        "session_id": "S-NOPE",
        "seq": 1,
        "type": "FAKE_EVENT",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
    })
    assert st == 400 and body == {"error": "UNKNOWN_TYPE"}

    # MISSING_FIELD
    st, body = await _send(engine, {"session_id": "S-NOPE", "seq": 1})
    assert st == 400 and body == {"error": "MISSING_FIELD"}

    print("PASS: test_validation_errors")


async def main() -> None:
    await test_night_0_exact_match()
    await test_gap_timeout_and_stale_seq()
    await test_validation_errors()
    print("\nALL TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
