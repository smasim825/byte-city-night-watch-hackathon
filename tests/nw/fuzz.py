"""Random differential fuzzer: the service's engine vs the independent oracle (tests/nw/oracle.py).

Generates random nights (every event type, INTERNAL transfers, holds, verdicts, freezes, rule updates,
hour and midnight crossings, duplicates, payload mismatches) and random rulesets whose rules read random
keywords (event fields, built-in facts, features) with random operators, values of the right and wrong
types, nesting, priorities with ties, disabled rules, stop/continue, freeze. One extra always-false rule
reads every built-in fact and feature, so every response carries every fact and each one is compared.

Engine only: the English compiler is replaced by the ground-truth rules (same as run.py without flags).

    python tests/nw/fuzz.py --nights 200 --seed 1 [--parallel 8] [--show 5]
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import random
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import os

import httpx

# No LLM: blank every key name before the app (and its load_dotenv) is imported, so nothing can spend quota.
for _k in ["GEMINI_API_KEYS", "GEMINI_API_KEY", "GOOGLE_API_KEY"] + [f"GEMINI_API_KEY_{i}" for i in range(1, 10)]:
    os.environ[_k] = ""

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))

from oracle import BUILTINS, EVENT_FIELDS, FEATURES, OUT, Oracle  # noqa: E402

TZ = "+06:00"
GEOS = ["Dhaka", "Rajshahi", "Sylhet", "dhaka"]
DEVICES = ["D-1", "D-2", "D-3", "D-4"]
CPS = ["X-1", "X-2", "X-3"]
AGENTS = ["AG-1", "AG-2", "AG-3"]
CARDS = ["K-1", "K-2", "K-3"]
MEMOS = ["invest bonus", "Cash", "টাকা পাঠাও", "Gift for AMMU", "", "Café bill", "CASH back", None, "ABSENT"]
CATS = ["GROCERY", "ELECTRONICS", "GAMBLING"]
COUNTRIES = ["BD", "US"]
BILLERS = ["ELECTRICITY", "GAS"]
METHODS = ["SMS_OTP", "CALL_CENTER"]
SEGMENTS = ["STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"]
BANDS = ["18-25", "26-35", "36-45", "46-59", "60+"]
RAILS = ["NPSB", "BEFTN", "RTGS", "INTERNAL"]
AMOUNTS = [50, 100, 101, 500, 5000, 9999, 10000, 20000, 50000, 120000]
DECISIONS = ["APPROVE", "HOLD", "DECLINE"]
REASONS = ["ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING", "DORMANT_REACTIVATION", "NONE"]

STR_POOL = GEOS + DEVICES + CPS + AGENTS + CARDS + [m for m in MEMOS if m not in (None, "ABSENT")] + CATS + COUNTRIES \
    + BILLERS + METHODS + SEGMENTS + BANDS + RAILS + ["TRANSFER", "LOGIN", "CARD_TXN", "MFS_CASHOUT", "FRAUD", "LEGIT",
                                                      "ONLINE", "POS", "C-1", "C-2", "A-1", "A-2", "2026-12-01"]

NUMERIC_HINT = {  # typical magnitudes so comparisons are sometimes true
    "account.balance": [0, 5000, 50000, 100000],
    "txn.hour": [0, 1, 22, 23],
    "txn.amount_pct_of_monthly_avg": [0, 50, 100, 300, 1000],
    "counterparty.first_seen_days": [0, 1, 7, 30, 365],
    "counterparty.mins_since_beneficiary_add": [0, 1, 5, 30, 60],
    "event.amount": AMOUNTS,
    "event.customer.account_age_days": [10, 100, 1000],
    "event.customer.last_active_days": [0, 1, 200],
    "event.customer.avg_monthly_out": [0, 10000, 30000],
    "event.ref_seq": [1, 3, 10],
}


def ts_str(t):
    return t.strftime("%Y-%m-%dT%H:%M:%S") + TZ


def rand_value_for(fact, rng):
    """A comparison value: usually the fact's own type, sometimes deliberately another type."""
    r = rng.random()
    if r < 0.06:
        return rng.choice([True, False, 1, 0, "1", "7000", None])
    if fact in NUMERIC_HINT or fact.startswith("f.") and not fact.startswith(("f.last", "f.new_device")):
        base = NUMERIC_HINT.get(fact, [0, 1, 2, 3, 5, 10, 20, 60, 100, 5000, 10000, 50000])
        return rng.choice(base) + rng.choice([0, 0, 1, -1])
    if fact in ("counterparty.is_new", "counterparty.confirmed_fraud", "txn.geo_is_home", "event.success"):
        return rng.choice([True, False])
    return rng.choice(STR_POOL)


ALL_FACTS = sorted(EVENT_FIELDS) + sorted(BUILTINS) + sorted(FEATURES)
UNDEFINED = ["f.risk_score", "f.out_count_45m", "txn.velocity", "customer.age", "event.customer.name"]


def rand_leaf(rng):
    fact = rng.choice(ALL_FACTS) if rng.random() > 0.05 else rng.choice(UNDEFINED)
    op = rng.choice(["eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing", "eq", "gte", "lte"])
    if op in ("in", "not_in"):
        value = [rand_value_for(fact, rng) for _ in range(rng.choice([0, 1, 2, 3]))]
    elif op == "contains_any":
        pool = [m for m in MEMOS if m not in (None, "ABSENT")] + ["cash", "café", "টাকা", "x", "GIFT"]
        value = [rng.choice(pool) for _ in range(rng.choice([0, 1, 2]))]
    elif op == "is_missing":
        value = None
    else:
        value = rand_value_for(fact, rng)
    return {"fact": fact, "op": op, "value": value}


def rand_cond(rng, depth=0):
    r = rng.random()
    if depth >= 3 or r < 0.45:
        return rand_leaf(rng)
    if r < 0.7:
        return {"all": [rand_cond(rng, depth + 1) for _ in range(rng.choice([0, 1, 2, 2, 3]))]}
    if r < 0.9:
        return {"any": [rand_cond(rng, depth + 1) for _ in range(rng.choice([0, 1, 2, 2, 3]))]}
    return {"not": rand_cond(rng, depth + 1)}


def rand_ruleset(rng, version, uid):
    rules = []
    n = rng.choice([1, 2, 3, 4, 5])
    for i in range(n):
        decision = rng.choice(DECISIONS)
        then = {"decision": decision, "reason": rng.choice(REASONS), "freeze": decision == "DECLINE" and rng.random() < 0.4}
        rid = rng.choice(["R-", "r-", "R_", "Z-", "R-1"]) + str(rng.randint(0, 12))
        while any(x["id"] == rid for x in rules):
            rid += "a"
        rules.append({
            "id": rid, "priority": rng.choice([10, 10, 20, -5, 2**40, 0]), "enabled": rng.random() > 0.15,
            "text": f"fuzz {uid} {version} {rid}", "when": rand_cond(rng), "then": then, "stop": rng.random() < 0.3,
        })
    # always false (empty any) but reads every built-in fact and feature
    allfacts = {"all": [{"any": []}] + [{"fact": f, "op": "is_missing", "value": None} for f in sorted(BUILTINS) + sorted(FEATURES)]}
    rules.append({"id": "ZZ-ALL", "priority": 999, "enabled": True, "text": f"fuzz {uid} {version} ZZ-ALL",
                  "when": allfacts, "then": {"decision": "DECLINE", "reason": "NONE", "freeze": True}, "stop": False})
    default = {"decision": rng.choice(["APPROVE", "APPROVE", "HOLD", "DECLINE"]), "reason": rng.choice(REASONS)}
    truth = {"version": version, "default": default, "rules": rules}
    raw = {"version": version, "default": default,
           "rules": [{"id": r["id"], "priority": r["priority"], "enabled": r["enabled"], "text": r["text"]} for r in rules]}
    return raw, truth


def gen_night(rng, sid, uid):
    ncust = rng.choice([2, 3, 4])
    custs = []
    for i in range(1, ncust + 1):
        custs.append({
            "id": f"C-{i}", "segment": rng.choice(SEGMENTS), "age_band": rng.choice(BANDS),
            "account_age_days": rng.choice([10, 100, 1000]), "last_active_days": rng.choice([0, 1, 200]),
            "avg_monthly_out": rng.choice([0, 10000, 30000]), "home_geo": rng.choice(GEOS[:3]),
        })
    accounts = [{"account_id": f"A-{i}", "customer_id": f"C-{i}", "balance": rng.choice([0, 5000, 50000, 200000])}
                for i in range(1, ncust + 1)]
    t = datetime(2026, 12, 10, rng.choice([21, 22, 23]), rng.randint(0, 59), rng.randint(0, 59))
    truths = {}
    raw, truth = rand_ruleset(rng, "R-1", uid)
    truths["R-1"] = truth
    events = []

    def env(typ):
        nonlocal t
        t += timedelta(seconds=rng.choice([1, 30, 59, 60, 61, 120, 299, 300, 301, 600, 1200, 1800]))
        e = {"session_id": sid, "seq": len(events) + 1, "type": typ, "ts": ts_str(t),
             "received_at": ts_str(t + timedelta(seconds=rng.randint(0, 5)))}
        return e

    e = env("SESSION_START")
    e["config"] = {"night_start": ts_str(t), "night_end": ts_str(t + timedelta(hours=6)),
                   "hold_capacity_per_hour": rng.choice([0, 1, 2, 3]), "gap_timeout_ms": 1500,
                   "accounts": accounts, "rules": raw}
    events.append(e)
    nev = rng.randint(15, 45)
    version = 1
    for _ in range(nev):
        c = rng.choice(custs)
        acc = "A-" + c["id"][2:]
        typ = rng.choices(
            ["TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "SALARY_CREDIT", "REMITTANCE_IN", "LOGIN",
             "DEVICE_CHANGE", "SIM_SWAP", "PASSWORD_RESET", "BENEFICIARY_ADD", "ANALYST_VERDICT", "RULES_UPDATE"],
            weights=[10, 5, 5, 3, 2, 2, 5, 2, 2, 2, 3, 4, 1])[0]
        e = env(typ)
        if typ == "RULES_UPDATE":
            version += 1
            raw, truth = rand_ruleset(rng, f"R-{version}", uid)
            truths[f"R-{version}"] = truth
            e["rules"] = raw
            events.append(e)
            continue
        if typ == "ANALYST_VERDICT":
            e["ref_seq"] = rng.randint(1, len(events) + 2)
            e["verdict"] = rng.choice(["FRAUD", "LEGIT", "FRAUD"])
            events.append(e)
            continue
        e["customer"] = copy.deepcopy(c)
        if typ in OUT or typ in ("SALARY_CREDIT", "REMITTANCE_IN"):
            e["account_id"] = acc
            e["amount"] = rng.choice(AMOUNTS) if rng.random() > 0.03 else 2**60 + rng.randint(0, 9)
        if typ == "TRANSFER":
            rail = rng.choice(RAILS)
            others = [a["account_id"] for a in accounts if a["account_id"] != acc]
            cpa = rng.choice(others) if rail == "INTERNAL" else rng.choice(CPS + others[:1])
            e.update({"rail": rail, "device_id": rng.choice(DEVICES), "geo": rng.choice(GEOS),
                      "counterparty": {"account_id": cpa, "bank": "Eastern Bank", "name": "Rakib Traders",
                                       "first_seen": rng.choice([None, None, "2026-12-10", "2026-12-09", "2025-01-31"])}})
        elif typ == "MFS_CASHOUT":
            e.update({"agent_id": rng.choice(AGENTS), "geo": rng.choice(GEOS)})
        elif typ == "CARD_TXN":
            e.update({"card_id": rng.choice(CARDS), "entry_mode": rng.choice(["ONLINE", "POS"]),
                      "merchant": {"id": "M-1", "category": rng.choice(CATS), "country": rng.choice(COUNTRIES)}})
        elif typ == "BILL_PAY":
            e["biller_category"] = rng.choice(BILLERS)
        elif typ == "SALARY_CREDIT":
            e["source"] = "ACME Ltd"
        elif typ == "REMITTANCE_IN":
            e["source_country"] = rng.choice(["AE", "MY"])
        elif typ == "LOGIN":
            e.update({"device_id": rng.choice(DEVICES), "geo": rng.choice(GEOS), "success": rng.random() < 0.5})
        elif typ == "DEVICE_CHANGE":
            e.update({"old_device_id": rng.choice(DEVICES), "new_device_id": rng.choice(DEVICES)})
        elif typ == "PASSWORD_RESET":
            e.update({"device_id": rng.choice(DEVICES), "method": rng.choice(METHODS)})
        elif typ == "BENEFICIARY_ADD":
            e["beneficiary"] = {"account_id": rng.choice(CPS + ["A-1", "A-2"]), "bank": "Eastern Bank", "name": "Rakib"}
        if typ in ("TRANSFER", "MFS_CASHOUT"):
            m = rng.choice(MEMOS)
            if m != "ABSENT":
                e["memo"] = m
        if rng.random() < 0.05:  # unlisted extra fields must be ignored, also by rules and features
            e["device_id_extra"] = "zzz"
            if typ in ("MFS_CASHOUT", "CARD_TXN"):
                e["device_id"] = rng.choice(DEVICES)
            if typ == "CARD_TXN":
                e["geo"] = rng.choice(GEOS)
        events.append(e)
    e = env("SESSION_END")
    events.append(e)
    return events, truths


def install_stub(table):
    import app.main as main
    from app.models import CompiledRule, CompiledRuleset

    class Stub:
        async def compile_ruleset(self, raw):
            return self.provisional_ruleset(raw)

        def provisional_ruleset(self, raw):
            rules = []
            for r in raw.get("rules", []):
                t = table[r["text"]]
                rules.append(CompiledRule(id=r["id"], priority=r["priority"], enabled=r["enabled"],
                                          when=copy.deepcopy(t["when"]), decision=t["then"]["decision"],
                                          reason=t["then"]["reason"], freeze=bool(t["then"].get("freeze")),
                                          stop=t["stop"]))
            return CompiledRuleset(version=raw["version"], default_decision=raw["default"]["decision"],
                                   default_reason=raw["default"]["reason"], rules=rules)

    main.bank_engine._compiler = Stub()
    return main.app


def canon(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False)


def retarget(ev, oracle, rng):
    """Most verdicts name a seq the oracle has held (open or already resolved), the rest stay random."""
    if ev["type"] == "ANALYST_VERDICT" and oracle.holds and rng.random() < 0.6:
        ev["ref_seq"] = rng.choice(sorted(oracle.holds))


def compare(stats, fails, show, tag, ev, rules, status_got, got, status_exp, exp):
    def bad(field, g, x):
        stats[f"fail:{field}"] += 1
        if len([f for f in fails if f[0] == field]) < show:
            fails.append((field, tag, g, x, ev, rules))

    stats["events"] += 1
    if exp is not None:
        stats[f"cov:{exp.get('decision')}:{','.join(exp.get('reason_codes', []))}"] += 1
        if exp.get("actions"):
            stats["cov:FREEZE"] += 1
        if len(exp.get("matched_rules", [])) > 1:
            stats["cov:multi-match"] += 1
    if status_got != status_exp:
        bad("status", (status_got, got), (status_exp, exp))
        return
    if status_exp != 200:
        stats["checks"] += 1
        if canon(got) != canon(exp):
            bad("error_body", got, exp)
        return
    for f in ("decision", "reason_codes", "matched_rules", "actions"):
        stats["checks"] += 1
        if canon(got.get(f)) != canon(exp.get(f)):
            bad(f, got.get(f), exp.get(f))
    if "balance_after" in exp:
        stats["checks"] += 1
        if canon(got.get("balance_after")) != canon(exp["balance_after"]):
            bad("balance_after", got.get("balance_after"), exp["balance_after"])
    elif got.get("balance_after") is not None:
        bad("balance_after_extra", got.get("balance_after"), None)
    if "facts" in exp:
        gf = got.get("facts") or {}
        for k, v in exp["facts"].items():
            stats["checks"] += 1
            stats["fact_checks"] += 1
            if k not in gf or canon(gf[k]) != canon(v):
                bad("fact:" + k, gf.get(k, "<absent>"), v)
        extra = [k for k in gf if k not in exp["facts"]]
        if extra:
            bad("facts_extra", extra, None)
    elif got.get("facts"):
        bad("facts_on_no_engine", got.get("facts"), None)


def body_of(r):
    try:
        return r.json()
    except Exception:  # noqa: BLE001
        return {"_raw": r.text[:200]}


async def play(client, events, truths, rng, stats, fails, show):
    oracle = Oracle(truths)
    first = {}
    for ev in events:
        retarget(ev, oracle, rng)
        status, exp = oracle.process(ev)
        r = await client.post("/decide", content=json.dumps(ev, ensure_ascii=False).encode())
        got = body_of(r)
        first[ev["seq"]] = (r.status_code, got)
        tag = f"{ev['session_id']} seq {ev['seq']} {ev['type']}"
        compare(stats, fails, show, tag, ev, oracle.rules, r.status_code, got, status, exp)
        # duplicates and mismatches, now and then
        if rng.random() < 0.08 and ev["seq"] > 1:
            q = rng.randint(1, ev["seq"])
            old = next(e for e in events if e["seq"] == q)
            r2 = await client.post("/decide", content=json.dumps(old, ensure_ascii=False).encode())
            stats["dup_checks"] += 1
            if (r2.status_code, canon(body_of(r2))) != (first[q][0], canon(first[q][1])):
                compare(stats, fails, show, tag + " dup", old, None, r2.status_code, body_of(r2), first[q][0], first[q][1])
            if old["type"] not in ("SESSION_START", "SESSION_END", "RULES_UPDATE") and "amount" in old:
                mm = copy.deepcopy(old)
                mm["amount"] = old["amount"] + 1
                r3 = await client.post("/decide", content=json.dumps(mm, ensure_ascii=False).encode())
                stats["dup_checks"] += 1
                compare(stats, fails, show, tag + " mismatch", mm, None, r3.status_code, body_of(r3), 409,
                        {"error": "PAYLOAD_MISMATCH"})


def invalid_variant(ev, rng):
    """One problem only, with the error the spec names for it."""
    bad = copy.deepcopy(ev)
    opts = []
    if "amount" in ev:
        opts += [("amount", 0, "INVALID_FIELD"), ("amount", -5, "INVALID_FIELD"), ("amount", "100", "INVALID_FIELD"),
                 ("amount", None, "MISSING_FIELD"), ("amount", True, "INVALID_FIELD"), ("amount", 10.5, "INVALID_FIELD")]
    if "customer" in ev:
        opts += [("customer", None, "MISSING_FIELD"), ("ts", "2026-12-10 23:00:00", "INVALID_FIELD"),
                 ("ts", "2026-12-10T23:00:00Z", "INVALID_FIELD"), ("type", "WIRE", "UNKNOWN_TYPE")]
    if ev["type"] == "TRANSFER":
        opts += [("rail", "SWIFT", "INVALID_FIELD"), ("account_id", "A-999", "UNKNOWN_ACCOUNT")]
    if not opts:
        return None
    field, val, code = rng.choice(opts)
    if val is None and field == "amount" and rng.random() < 0.5:
        del bad["amount"]
    else:
        bad[field] = val
    return bad, code


async def play_ooo(client, events, truths, rng, stats, fails, show, lat):
    """Waves of 1-30 consecutive seqs sent at once in random order (stagger <= 100 ms), drops, duplicates inside
    waves, invalid copies that must not take a seq's turn, and late copies of dropped seqs (STALE_SEQ)."""
    n = len(events)
    dropped = set()
    waves, i = [], 1  # seq 1 (SESSION_START) is sent alone first
    while i < n:
        size = rng.choice([1, 1, 2, 2, 3, 4, 5, 6]) if rng.random() > 0.12 else rng.randint(10, 30)
        waves.append(list(range(i + 1, min(n, i + size) + 1)))
        i += size
    for w in waves:
        for q in w:
            if q < n and rng.random() < 0.06:
                dropped.add(q)
    oracle = Oracle(truths)
    exp = {}
    for ev in events:
        if ev["seq"] in dropped:
            continue
        retarget(ev, oracle, rng)
        exp[ev["seq"]] = oracle.process(ev)
    by_seq = {e["seq"]: e for e in events}
    got = {}

    async def send(payload, delay, key):
        await asyncio.sleep(delay)
        t0 = asyncio.get_running_loop().time()
        r = await client.post("/decide", content=json.dumps(payload, ensure_ascii=False).encode())
        dt = asyncio.get_running_loop().time() - t0
        lat.append(dt)
        got.setdefault(key, []).append((r.status_code, body_of(r), payload))

    await send(events[0], 0, 1)
    for w in waves:
        items = []
        for q in w:
            if q in dropped:
                continue
            items.append((by_seq[q], q))
            if rng.random() < 0.1:
                items.append((by_seq[q], q))  # duplicate in flight
            if rng.random() < 0.05:
                iv = invalid_variant(by_seq[q], rng)
                if iv:
                    items.append((iv[0], ("bad", q, iv[1])))
        rng.shuffle(items)
        await asyncio.gather(*(send(p, rng.uniform(0, 0.1), k) for p, k in items))
    for key, answers in got.items():
        for status, body, payload in answers:
            tag = f"{payload['session_id']} seq {payload['seq']} {payload.get('type')}"
            if isinstance(key, tuple):
                compare(stats, fails, show, tag + " invalid", payload, None, status, body, 400, {"error": key[2]})
                continue
            es, eb = exp[key]
            compare(stats, fails, show, tag, payload, truths, status, body, es, eb)
    if dropped:
        await asyncio.sleep(4.2)
        for q in sorted(dropped):
            r = await client.post("/decide", content=json.dumps(by_seq[q], ensure_ascii=False).encode())
            stats["late_checks"] += 1
            compare(stats, fails, show, f"late copy of seq {q}", by_seq[q], None, r.status_code, body_of(r), 409,
                    {"error": "STALE_SEQ"})


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--nights", type=int, default=200)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--parallel", type=int, default=8)
    ap.add_argument("--show", type=int, default=3)
    ap.add_argument("--ooo", action="store_true", help="waves, rushes, drops, in-flight duplicates, late copies")
    args = ap.parse_args()
    rng = random.Random(args.seed)
    nights = []
    table = {}
    for i in range(args.nights):
        sid = f"FZ-{args.seed}-{i}"
        events, truths = gen_night(rng, sid, f"{args.seed}.{i}")
        for tr in truths.values():
            for r in tr["rules"]:
                table[r["text"]] = r
        nights.append((events, truths, random.Random(rng.random())))
    app = install_stub(table)
    stats, fails, lat = Counter(), [], []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fz.test", timeout=30) as client:
        for k in range(0, len(nights), args.parallel):
            if args.ooo:
                await asyncio.gather(*(play_ooo(client, ev, tr, r, stats, fails, args.show, lat)
                                       for ev, tr, r in nights[k:k + args.parallel]))
            else:
                await asyncio.gather(*(play(client, ev, tr, r, stats, fails, args.show) for ev, tr, r in nights[k:k + args.parallel]))
    if lat:
        lat.sort()
        print(f"latency: n={len(lat)} p50={lat[len(lat)//2]:.2f}s p99={lat[int(len(lat)*0.99)]:.2f}s max={lat[-1]:.2f}s")
    print(f"nights {args.nights}  late {stats['late_checks']}  events {stats['events']}  checks {stats['checks']}  fact checks {stats['fact_checks']}  dup checks {stats['dup_checks']}")
    print("coverage:", dict(sorted((k[4:], v) for k, v in stats.items() if k.startswith("cov:"))))
    bad = {k: v for k, v in stats.items() if k.startswith("fail:")}
    print("FAILURES:", dict(sorted(bad.items(), key=lambda kv: -kv[1])) if bad else "none")
    for field, tag, g, x, ev, rules in fails[:40]:
        print(f"\n--- {field} @ {tag}\n got {canon(g)[:400]}\n exp {canon(x)[:400]}\n event {canon(ev)[:600]}")


if __name__ == "__main__":
    asyncio.run(main())
