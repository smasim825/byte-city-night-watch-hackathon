"""Comprehensive verification suite for Night Watch (all 9 scoring dimensions).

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


def _cust(cid: str = "C-1") -> dict:
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 500,
        "last_active_days": 1,
        "avg_monthly_out": 20000,
        "home_geo": "Dhaka",
    }


def _session_start(
    sid: str,
    accounts: list[dict],
    rules: list[dict],
    hold_cap: int = 5,
    gap_ms: int = 150,
) -> dict:
    return {
        "session_id": sid,
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": hold_cap,
            "gap_timeout_ms": gap_ms,
            "accounts": accounts,
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": rules,
            },
        },
    }


async def test_night_0_exact_match() -> None:
    """Replay Night_Watch_Night_0.json including out-of-order wave [4, 3]."""
    fixture_path = ROOT / "tests" / "fixtures" / "Night_Watch_Night_0.json"
    data = json.loads(fixture_path.read_text(encoding="utf-8"))
    by_seq = {d["event"]["seq"]: d for d in data["deliveries"]}

    engine = _make_engine()

    st, body = await _send(engine, by_seq[1]["event"])
    assert st == 200 and body == by_seq[1]["body"]

    st, body = await _send(engine, by_seq[2]["event"])
    assert st == 200 and body == by_seq[2]["body"]

    # Out-of-order wave: seq 4 arrives 50ms BEFORE seq 3
    task_4 = asyncio.create_task(_send(engine, by_seq[4]["event"]))
    await asyncio.sleep(0.05)
    task_3 = asyncio.create_task(_send(engine, by_seq[3]["event"]))
    (st3, body3), (st4, body4) = await asyncio.gather(task_3, task_4)
    assert st3 == 200 and body3 == by_seq[3]["body"]
    assert st4 == 200 and body4 == by_seq[4]["body"]

    st, body = await _send(engine, by_seq[5]["event"])
    assert st == 200 and body == by_seq[5]["body"]

    st, body = await _send(engine, by_seq[6]["event"])
    exp = by_seq[6]["body"]
    assert st == 200
    for field in ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts"):
        assert body[field] == exp[field], f"seq 6 field '{field}': got {body[field]} != {exp[field]}"

    # Idempotency & PAYLOAD_MISMATCH
    st_dup, body_dup = await _send(engine, by_seq[6]["event"])
    assert st_dup == 200 and body_dup == body

    bad_6 = dict(by_seq[6]["event"], amount=99999)
    st_mm, body_mm = await _send(engine, bad_6)
    assert st_mm == 409 and body_mm == {"error": "PAYLOAD_MISMATCH"}

    st, body = await _send(engine, by_seq[7]["event"])
    assert st == 200 and body == by_seq[7]["body"]
    print("PASS: test_night_0_exact_match")


async def test_gap_timeout_and_stale_seq() -> None:
    """Verify gap_timeout_ms skips a dropped seq and rejects late arrival with 409 STALE_SEQ."""
    engine = _make_engine()
    start_ev = _session_start("S-GAP", [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}], [])
    st, _ = await _send(engine, start_ev)
    assert st == 200

    ev3 = {
        "session_id": "S-GAP",
        "seq": 3,
        "type": "SESSION_END",
        "ts": "2026-12-10T22:05:00+06:00",
        "received_at": "2026-12-10T22:05:00+06:00",
    }
    st3, body3 = await _send(engine, ev3)
    assert st3 == 200 and body3["decision"] == "ACK"

    ev2 = {
        "session_id": "S-GAP",
        "seq": 2,
        "type": "SIM_SWAP",
        "ts": "2026-12-10T22:02:00+06:00",
        "received_at": "2026-12-10T22:06:00+06:00",
        "customer": _cust("C-1"),
    }
    st2, body2 = await _send(engine, ev2)
    assert st2 == 409 and body2 == {"error": "STALE_SEQ"}
    print("PASS: test_gap_timeout_and_stale_seq")


async def test_rush_hour_concurrency() -> None:
    """30 simultaneous withdrawals of 1000 from a 10000 balance -> 10 APPROVE, 20 INSUFFICIENT_FUNDS."""
    engine = _make_engine()
    st, _ = await _send(
        engine,
        _session_start("S-RUSH", [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}], []),
    )
    assert st == 200

    events = []
    for i in range(30):
        seq = i + 2
        events.append({
            "session_id": "S-RUSH",
            "seq": seq,
            "type": "BILL_PAY",
            "ts": f"2026-12-10T22:01:{i:02d}+06:00",
            "received_at": f"2026-12-10T22:01:{i:02d}+06:00",
            "customer": _cust("C-1"),
            "account_id": "A-1",
            "amount": 1000,
            "biller_category": "ELECTRICITY",
        })

    # Fire in reverse order concurrently to stress both concurrency & OOO buffering
    results = await asyncio.gather(*[_send(engine, ev) for ev in reversed(events)])
    approves = [b for s, b in results if s == 200 and b["decision"] == "APPROVE"]
    declines = [b for s, b in results if s == 200 and b["reason_codes"] == ["INSUFFICIENT_FUNDS"]]
    assert len(approves) == 10, f"Expected 10 approves, got {len(approves)}"
    assert len(declines) == 20, f"Expected 20 insufficient funds, got {len(declines)}"
    assert engine.sessions["S-RUSH"].accounts["A-1"] == 0
    print("PASS: test_rush_hour_concurrency")


async def test_freeze_and_money_in() -> None:
    """DECLINE with freeze freezes future money-out, but SALARY_CREDIT still credits frozen account."""
    engine = _make_engine()
    rules = [{
        "id": "R-FREEZE",
        "priority": 10,
        "enabled": True,
        "text": "If the amount is 5000 Taka or more, then decline it as card testing, freeze the account, and don't check any further rules.",
    }]
    st, _ = await _send(
        engine,
        _session_start("S-FRZ", [{"account_id": "A-1", "customer_id": "C-1", "balance": 20000}], rules),
    )
    assert st == 200

    # seq 2: triggers freeze
    st2, b2 = await _send(engine, {
        "session_id": "S-FRZ",
        "seq": 2,
        "type": "BILL_PAY",
        "ts": "2026-12-10T22:05:00+06:00",
        "received_at": "2026-12-10T22:05:00+06:00",
        "customer": _cust("C-1"),
        "account_id": "A-1",
        "amount": 5000,
        "biller_category": "GAS",
    })
    assert st2 == 200 and b2["decision"] == "DECLINE"
    assert b2["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert b2["balance_after"] == 20000

    # seq 3: small withdrawal blocked by ACCOUNT_FROZEN (no rules evaluated)
    st3, b3 = await _send(engine, {
        "session_id": "S-FRZ",
        "seq": 3,
        "type": "BILL_PAY",
        "ts": "2026-12-10T22:06:00+06:00",
        "received_at": "2026-12-10T22:06:00+06:00",
        "customer": _cust("C-1"),
        "account_id": "A-1",
        "amount": 100,
        "biller_category": "GAS",
    })
    assert st3 == 200 and b3["decision"] == "DECLINE"
    assert b3["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert b3["matched_rules"] == [] and b3["actions"] == []

    # seq 4: SALARY_CREDIT still credits frozen account
    st4, b4 = await _send(engine, {
        "session_id": "S-FRZ",
        "seq": 4,
        "type": "SALARY_CREDIT",
        "ts": "2026-12-10T22:07:00+06:00",
        "received_at": "2026-12-10T22:07:00+06:00",
        "customer": _cust("C-1"),
        "account_id": "A-1",
        "amount": 15000,
        "source": "ACME",
    })
    assert st4 == 200 and b4["decision"] == "APPROVE" and b4["balance_after"] == 35000
    print("PASS: test_freeze_and_money_in")


async def test_hold_capacity_and_analyst_verdicts() -> None:
    """Verify hold_capacity_per_hour, ANALYST_VERDICT (LEGIT internal credit + FRAUD release & confirmed_fraud)."""
    engine = _make_engine()
    rules = [
        {
            "id": "R-CONFIRMED",
            "priority": 5,
            "enabled": True,
            "text": "If the payee has been confirmed as a fraudster, then decline it as mule activity, and don't check any further rules.",
        },
        {
            "id": "R-HOLD",
            "priority": 10,
            "enabled": True,
            "text": "If the amount is 1000 Taka or more, then hold it for the analysts as a social engineering scam, and keep checking the rest.",
        },
    ]
    accounts = [
        {"account_id": "A-1", "customer_id": "C-1", "balance": 10000},
        {"account_id": "A-2", "customer_id": "C-2", "balance": 5000},
    ]
    st, _ = await _send(engine, _session_start("S-HOLD", accounts, rules, hold_cap=2))
    assert st == 200

    # seq 2: INTERNAL transfer held (capacity 1/2 used); A-2 NOT credited yet
    st2, b2 = await _send(engine, {
        "session_id": "S-HOLD",
        "seq": 2,
        "type": "TRANSFER",
        "ts": "2026-12-10T22:10:00+06:00",
        "received_at": "2026-12-10T22:10:00+06:00",
        "customer": _cust("C-1"),
        "account_id": "A-1",
        "amount": 2000,
        "rail": "INTERNAL",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "A-2", "bank": "Byte City Bank", "name": "Bob", "first_seen": None},
    })
    assert st2 == 200 and b2["decision"] == "HOLD" and b2["balance_after"] == 8000
    assert engine.sessions["S-HOLD"].accounts["A-2"] == 5000

    # seq 3: ANALYST_VERDICT LEGIT -> credits A-2; does NOT restore hold capacity
    st3, _ = await _send(engine, {
        "session_id": "S-HOLD",
        "seq": 3,
        "type": "ANALYST_VERDICT",
        "ts": "2026-12-10T22:11:00+06:00",
        "received_at": "2026-12-10T22:11:00+06:00",
        "ref_seq": 2,
        "verdict": "LEGIT",
    })
    assert st3 == 200 and engine.sessions["S-HOLD"].accounts["A-2"] == 7000

    # seq 4: External transfer to X-BAD held (capacity 2/2 used)
    st4, b4 = await _send(engine, {
        "session_id": "S-HOLD",
        "seq": 4,
        "type": "TRANSFER",
        "ts": "2026-12-10T22:12:00+06:00",
        "received_at": "2026-12-10T22:12:00+06:00",
        "customer": _cust("C-1"),
        "account_id": "A-1",
        "amount": 1500,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "X-BAD", "bank": "Other", "name": "Scammer", "first_seen": None},
    })
    assert st4 == 200 and b4["decision"] == "HOLD" and b4["balance_after"] == 6500

    # seq 5: ANALYST_VERDICT FRAUD -> releases 1500 back to A-1 (8000) & marks X-BAD confirmed_fraud
    st5, _ = await _send(engine, {
        "session_id": "S-HOLD",
        "seq": 5,
        "type": "ANALYST_VERDICT",
        "ts": "2026-12-10T22:13:00+06:00",
        "received_at": "2026-12-10T22:13:00+06:00",
        "ref_seq": 4,
        "verdict": "FRAUD",
    })
    assert st5 == 200 and engine.sessions["S-HOLD"].accounts["A-1"] == 8000

    # seq 6: Another HOLD in same hour (22:xx) -> HOLD_CAPACITY_EXCEEDED -> APPROVE
    st6, b6 = await _send(engine, {
        "session_id": "S-HOLD",
        "seq": 6,
        "type": "BILL_PAY",
        "ts": "2026-12-10T22:15:00+06:00",
        "received_at": "2026-12-10T22:15:00+06:00",
        "customer": _cust("C-1"),
        "account_id": "A-1",
        "amount": 1000,
        "biller_category": "WATER",
    })
    assert st6 == 200 and b6["decision"] == "APPROVE"
    assert b6["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert b6["matched_rules"] == ["R-HOLD"]
    assert b6["balance_after"] == 7000

    # seq 7: Transfer to X-BAD now declined by R-CONFIRMED (counterparty.confirmed_fraud == true)
    st7, b7 = await _send(engine, {
        "session_id": "S-HOLD",
        "seq": 7,
        "type": "TRANSFER",
        "ts": "2026-12-10T22:16:00+06:00",
        "received_at": "2026-12-10T22:16:00+06:00",
        "customer": _cust("C-1"),
        "account_id": "A-1",
        "amount": 500,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "X-BAD", "bank": "Other", "name": "Scammer", "first_seen": None},
    })
    assert st7 == 200 and b7["decision"] == "DECLINE"
    assert b7["matched_rules"] == ["R-CONFIRMED"]
    assert b7["facts"]["counterparty.confirmed_fraud"] is True
    print("PASS: test_hold_capacity_and_analyst_verdicts")


async def test_quoted_memo_rule_parser_and_bangla() -> None:
    """Quoted strings containing 'approve'/'hold' must not hijack outcome extraction; Bangla contains_any works."""
    engine = _make_engine()
    rules = [{
        "id": "R-MEMO",
        "priority": 10,
        "enabled": True,
        "text": 'If the memo contains any of these, ignoring case: "approve now", "hold cash", "টাকা পাঠাও", then decline it as a social engineering scam, and don\'t check any further rules.',
    }]
    st, _ = await _send(
        engine,
        _session_start("S-MEMO", [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}], rules),
    )
    assert st == 200

    st2, b2 = await _send(engine, {
        "session_id": "S-MEMO",
        "seq": 2,
        "type": "MFS_CASHOUT",
        "ts": "2026-12-10T22:20:00+06:00",
        "received_at": "2026-12-10T22:20:00+06:00",
        "customer": _cust("C-1"),
        "account_id": "A-1",
        "amount": 500,
        "agent_id": "AG-1",
        "geo": "Dhaka",
        "memo": "জরুরি টাকা পাঠাও প্লিজ",
    })
    assert st2 == 200 and b2["decision"] == "DECLINE"
    assert b2["reason_codes"] == ["SOCIAL_ENGINEERING_SCAM"]
    assert b2["matched_rules"] == ["R-MEMO"]
    print("PASS: test_quoted_memo_rule_parser_and_bangla")


async def test_validation_errors() -> None:
    """Verify 400 validation errors do not consume seq or mutate state."""
    engine = _make_engine()
    st, body = await _send(engine, {
        "session_id": "S-NOPE",
        "seq": 2,
        "type": "SESSION_END",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
    })
    assert st == 400 and body == {"error": "UNKNOWN_SESSION"}

    st, body = await _send(engine, {
        "session_id": "S-NOPE",
        "seq": 1,
        "type": "FAKE_EVENT",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
    })
    assert st == 400 and body == {"error": "UNKNOWN_TYPE"}

    st, body = await _send(engine, {"session_id": "S-NOPE", "seq": 1})
    assert st == 400 and body == {"error": "MISSING_FIELD"}
    print("PASS: test_validation_errors")


async def main() -> None:
    await test_night_0_exact_match()
    await test_gap_timeout_and_stale_seq()
    await test_rush_hour_concurrency()
    await test_freeze_and_money_in()
    await test_hold_capacity_and_analyst_verdicts()
    await test_quoted_memo_rule_parser_and_bangla()
    await test_validation_errors()
    print("\nALL 7 TEST SUITES PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
