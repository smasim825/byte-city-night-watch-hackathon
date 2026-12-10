"""Measures the English -> rule compiler on its own, one rule text at a time.

Compiles every rule text of the test nights (all 49 features, all 8 built-in facts, the
type/missing/negation traps) plus the extra texts below with app.rule_compiler, and compares
each result with the ground truth. Needs the LLM key in .env (without one, only the two
Night 0 patterns compile).

    python tests/nw/check_compiler.py            # summary + every wrong rule
    python tests/nw/check_compiler.py --show     # also print what the compiler produced
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))

import nights as N  # noqa: E402
from nights import L, R  # noqa: E402
from oracle import KEYWORDS  # noqa: E402

EXTRA = [
    R("X-1", 0, "Decline it as a dormant reactivation and freeze the account when both of these are true: the "
      "customer was last active 365 days ago or more, and the amount is more than 20000 Taka. Once that matches, "
      "don't check any further rules.",
      {"all": [L("event.customer.last_active_days", "gte", 365), L("event.amount", "gt", 20000)]}, "DECLINE",
      "DORMANT_REACTIVATION", True, freeze=True),
    R("X-2", 0, "If the customer's account was opened no more than 30 days ago and either the transfer is sent by "
      'BEFTN or the payee\'s bank is one of these: "Eastern Bank", "City Bank", hold it for the analysts as mule '
      "activity, and keep checking the rest.",
      {"all": [L("event.customer.account_age_days", "lte", 30),
               {"any": [L("event.rail", "eq", "BEFTN"),
                        L("event.counterparty.bank", "in", ["Eastern Bank", "City Bank"])]}]}, "HOLD",
      "MULE_ACTIVITY", False),
    R("X-3", 0, "Hold it for the analysts as card testing if all of these are true: the card was used online; the "
      'merchant\'s country is something other than "BD"; the same card made at least 3 card payments of 100 Taka or '
      "less in the 10 minutes before this one. Keep checking the rest.",
      {"all": [L("event.entry_mode", "eq", "ONLINE"), L("event.merchant.country", "neq", "BD"),
               L("f.small_card_10m", "gte", 3)]}, "HOLD", "CARD_TESTING", False),
    R("X-4", 0, "If the customer has failed to log in 3 or more times in the 50 minutes before this event, decline "
      "it as an account takeover and keep checking the rest.", L("f.undefined_window", "gte", 3), "DECLINE",
      "ACCOUNT_TAKEOVER", False),
    R("X-5", 0, "Approve it with no fraud reason if all of an empty list of conditions are met, which is always "
      "true, and don't check any further rules.", {"all": []}, "APPROVE", "NONE", True),
    R("X-6", 0, 'If it\'s a bill payment and the biller category is none of these: "ELECTRICITY", "GAS", "WATER", '
      "hold it for the analysts as a social engineering scam, and keep checking the rest.",
      {"all": [L("event.type", "eq", "BILL_PAY"),
               L("event.biller_category", "not_in", ["ELECTRICITY", "GAS", "WATER"])]}, "HOLD",
      "SOCIAL_ENGINEERING_SCAM", False),
    R("X-7", 0, "If either the MFS agent who paid the cash out is missing or null or the memo contains any of "
      'these, ignoring case: "জরুরি", "urgent", hold it for the analysts as a social engineering scam, and keep '
      "checking the rest.",
      {"any": [L("event.agent_id", "is_missing"), L("event.memo", "contains_any", ["জরুরি", "urgent"])]}, "HOLD",
      "SOCIAL_ENGINEERING_SCAM", False),
    R("X-8", 0, "If the account has already sent 4 or more outgoing payments (transfers, MFS cash-outs, card "
      "payments or bill payments) in the 60 minutes before this one and the customer's average monthly outgoing "
      "amount is less than 1000 Taka, decline it as mule activity, freeze the account, and don't check any further "
      "rules.",
      {"all": [L("f.out_cnt_60m", "gte", 4), L("event.customer.avg_monthly_out", "lt", 1000)]}, "DECLINE",
      "MULE_ACTIVITY", True, freeze=True),
    R("X-9", 0, "Hold it for the analysts as an account takeover when it is not the case that both the customer's "
      "latest successful login was 30 minutes ago or less and the new device of the customer's latest device change "
      'is equal to "D-7". Keep checking the rest.',
      {"not": {"all": [L("f.mins_since_login", "lte", 30), L("f.new_device", "eq", "D-7")]}}, "HOLD",
      "ACCOUNT_TAKEOVER", False),
]


EXTRA += [
    R("Y-1", 0, "Hold it for the analysts as mule activity, and keep checking the rest, whenever the number of "
      "different accounts that sent transfers to this same payee account in the 15 minutes before this one, counting "
      "this one, is 3 or more.", L("f.senders_15m", "gte", 3), "HOLD", "MULE_ACTIVITY", False),
    R("Y-2", 0, "If 2 or more different accounts had already sent transfers to the same payee account in the 60 "
      "minutes before this one, not counting this one, decline it as mule activity and don't check any further "
      "rules.", L("f.payers_60m", "gte", 2), "DECLINE", "MULE_ACTIVITY", True),
    R("Y-3", 0, "If the customer made 3 or more MFS cash-outs in the 60 minutes before this one, and the MFS agent "
      'who paid the cash out is one of "AG-7", "AG-9", hold it for the analysts as mule activity, and keep checking '
      "the rest.", {"all": [L("f.cash_count_60m", "gte", 3), L("event.agent_id", "in", ["AG-7", "AG-9"])]}, "HOLD",
      "MULE_ACTIVITY", False),
    R("Y-4", 0, "Decline it as card testing, freeze the account and don't check any further rules when the same card "
      "already made at least 4 card payments in the 5 minutes before this one.", L("f.card_cnt_5m", "gte", 4),
      "DECLINE", "CARD_TESTING", True, freeze=True),
    R("Y-5", 0, "If the largest card payment on the same card in the 30 minutes before this one, not counting this "
      "one, is less than 200 Taka and the amount is more than 20000 Taka, hold it for the analysts as card testing, "
      "and keep checking the rest.", {"all": [L("f.card_max_30m", "lt", 200), L("event.amount", "gt", 20000)]},
      "HOLD", "CARD_TESTING", False),
    R("Y-6", 0, "If the customer has failed to log in 1 or more times in the 25 minutes before this event and the "
      "customer's latest password reset was done by \"CALL_CENTER\", decline it as an account takeover, freeze the "
      "account, and don't check any further rules.",
      {"all": [L("f.failed_25m", "gte", 1), L("f.last_reset_method", "eq", "CALL_CENTER")]}, "DECLINE",
      "ACCOUNT_TAKEOVER", True, freeze=True),
    R("Y-7", 0, "Hold it for the analysts as a dormant reactivation, and keep checking the rest, if all of these are "
      "true: the customer was last active 180 days ago or more; the amount is at least 80 as a percentage of what "
      "the customer could still spend from the account just before this event; it was made outside the customer's "
      "home district, that is, whether it was made in the customer's home district is false.",
      {"all": [L("event.customer.last_active_days", "gte", 180), L("undefined.pct_of_balance", "gte", 80),
               L("txn.geo_is_home", "eq", False)]}, "HOLD", "DORMANT_REACTIVATION", False),
    R("Y-8", 0, "If what the customer could still spend from the account just before this event is 100000 Taka or "
      "more and the customer first paid this payee 2 days ago or less, approve it with no fraud reason, and don't "
      "check any further rules.", {"all": [L("account.balance", "gte", 100000),
                                            L("counterparty.first_seen_days", "lte", 2)]}, "APPROVE", "NONE", True),
    R("Y-9", 0, "Decline it as a social engineering scam when either the customer last added this payee as a "
      "beneficiary 10 minutes ago or less or the bank's analysts have confirmed this payee as a fraudster. Don't "
      "check any further rules.", {"any": [L("counterparty.mins_since_beneficiary_add", "lte", 10),
                                            L("counterparty.confirmed_fraud", "eq", True)]}, "DECLINE",
      "SOCIAL_ENGINEERING_SCAM", True),
    R("Y-10", 0, "If the number of different customers who logged in or sent transfers on the same device in the 60 "
      "minutes before this event is 3 or more, hold it for the analysts as an account takeover, and keep checking "
      "the rest.", L("f.dev_people_60m", "gte", 3), "HOLD", "ACCOUNT_TAKEOVER", False),
    R("Y-11", 0, "If the total amount of the outgoing payments (transfers, MFS cash-outs, card payments or bill "
      "payments) from the same account in the 30 minutes before this one, counting this one, is 150000 Taka or more, "
      "and the hour on the Dhaka clock is 1 or more and 5 or less, decline it as mule activity, and keep checking the "
      "rest.", {"all": [L("f.out_sum_30m_inc", "gte", 150000), L("txn.hour", "gte", 1), L("txn.hour", "lte", 5)]},
      "DECLINE", "MULE_ACTIVITY", False),
    R("Y-12", 0, "Approve it with no fraud reason and don't check any further rules if the customer's segment is "
      "something other than \"STUDENT\" and the memo of the latest earlier transfer or MFS cash-out from the same "
      "account is missing or null.", {"all": [L("event.customer.segment", "neq", "STUDENT"),
                                             L("f.last_out_memo", "is_missing")]}, "APPROVE", "NONE", True),
    R("Y-13", 0, "If it is not the case that either the transfer is sent by INTERNAL or the payee's bank is equal to "
      "\"Byte City Bank\", and the amount is 25000 Taka or more, hold it for the analysts as an account takeover, "
      "and keep checking the rest.",
      {"all": [{"not": {"any": [L("event.rail", "eq", "INTERNAL"),
                                L("event.counterparty.bank", "eq", "Byte City Bank")]}},
               L("event.amount", "gte", 25000)]}, "HOLD", "ACCOUNT_TAKEOVER", False),
    R("Y-14", 0, "If the customer's age band is none of these: \"18-25\", and the minutes since the customer's latest "
      "device change are 5 or less, and the number of different devices the customer logged in from in the 60 "
      "minutes before this event is 2 or more, decline it as an account takeover, freeze the account, and don't "
      "check any further rules.",
      {"all": [L("event.customer.age_band", "not_in", ["18-25"]), L("f.mins_since_device_change", "lte", 5),
               L("f.devices_60m", "gte", 2)]}, "DECLINE", "ACCOUNT_TAKEOVER", True, freeze=True),
]


def canon(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False)


def norm(c):
    """Order-insensitive, flattening normal form so equivalent conditions compare equal."""
    if not isinstance(c, dict):
        return c
    if "fact" in c:
        op = c.get("op")
        return {"fact": c["fact"] if c["fact"] in KEYWORDS else "<not in keyword table>", "op": op,
                "value": None if op == "is_missing" else c.get("value")}
    if "not" in c:
        return {"not": norm(c["not"])}
    for key in ("all", "any"):
        if key in c:
            kids = []
            for k in c[key]:
                nk = norm(k)
                if isinstance(nk, dict) and key in nk:
                    kids.extend(nk[key])
                else:
                    kids.append(nk)
            if len(kids) == 1:
                return kids[0]
            return {key: sorted(kids, key=canon)}
    return c


def same_rule(got, truth):
    problems = []
    if canon(norm(got.get("when"))) != canon(norm(truth["when"])):
        problems.append("condition")
    gt, tt = got.get("then", {}), truth["then"]
    for f in ("decision", "reason"):
        if gt.get(f) != tt[f]:
            problems.append(f)
    if bool(gt.get("freeze", False)) != bool(tt.get("freeze", False)):
        problems.append("freeze")
    if got.get("stop") != truth["stop"]:
        problems.append("stop")
    return problems


async def remote(base, token, corpus, show, batch):
    """Compile every text on the deployed service through /debug/compile (its own keys and models)."""
    import httpx

    ok = failed = 0
    hows = {}
    async with httpx.AsyncClient(base_url=base.rstrip("/"), timeout=120) as client:
        for i in range(0, len(corpus), batch):
            chunk = corpus[i:i + batch]
            r = await client.post("/debug/compile", json={"texts": [c["text"] for c in chunk], "fresh": True},
                                  headers={"x-debug-token": token})
            data = r.json()
            print(f"-- batch {i // batch + 1}: {data.get('seconds')}s")
            for truth, res in zip(chunk, data["results"]):
                hows[res["how"]] = hows.get(res["how"], 0) + 1
                got = {"when": res["when"], "then": res["then"], "stop": res["stop"]}
                problems = same_rule(got, truth)
                if problems:
                    failed += 1
                    print(f"WRONG  {truth['id']:<8} [{res['how']} via {res['source']}] wrong: {', '.join(problems)}")
                    print(f"       got  : {canon({'when': norm(res['when']), 'then': res['then'], 'stop': res['stop']})[:900]}")
                    print(f"       truth: {canon({'when': norm(truth['when']), 'then': truth['then'], 'stop': truth['stop']})[:900]}")
                    if show:
                        for c in res["candidates"]:
                            print(f"         cand {c['source']}: problems={c['problems'][:3]} when={canon(norm(c['when'])) if c['when'] else None}"[:900])
                else:
                    ok += 1
                    if show:
                        print(f"ok     {truth['id']:<8} [{res['how']}]")
            print("   stats:", data.get("stats"))
    print(f"\nRemote compiler: {ok}/{len(corpus)} exact, {failed} wrong   how: {hows}")
    return 0 if failed == 0 else 1


async def main():
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    show = "--show" in sys.argv
    corpus = N.rule_corpus() + EXTRA
    if "--hard" in sys.argv:  # only the second-wave trap rules (tests/nw/test_night_2.py)
        from test_night_2 import hard_nights
        seen = {}
        for n in hard_nights():
            for rs in n.truth.values():
                for r in rs["rules"]:
                    seen.setdefault(r["text"], r)
        corpus = list(seen.values())
    if "--base-url" in sys.argv:
        base = sys.argv[sys.argv.index("--base-url") + 1]
        token = (ROOT.parent / ".debug_token").read_text().strip()
        batch = int(sys.argv[sys.argv.index("--batch") + 1]) if "--batch" in sys.argv else 6
        return await remote(base, token, corpus, show, batch)
    from app.rule_compiler import RuleCompiler

    compiler = RuleCompiler()
    ok = failed = errors = 0
    t_all = time.perf_counter()
    for r in corpus:
        t0 = time.perf_counter()
        try:
            got = await compiler._compile_single_rule(r["text"])
        except Exception as exc:
            errors += 1
            print(f"ERROR  {r['id']:<8} could not compile ({type(exc).__name__}: {str(exc)[:120]})")
            continue
        secs = time.perf_counter() - t0
        problems = same_rule(got, r)
        if problems:
            failed += 1
            print(f"WRONG  {r['id']:<8} {secs:4.1f}s  wrong: {', '.join(problems)}")
            print(f"       text : {r['text'][:400]}")
            print(f"       got  : {canon({'when': norm(got.get('when')), 'then': got.get('then'), 'stop': got.get('stop')})[:1500]}")
            print(f"       truth: {canon({'when': norm(r['when']), 'then': r['then'], 'stop': r['stop']})[:1500]}")
        else:
            ok += 1
            if show:
                print(f"ok     {r['id']:<8} {secs:4.1f}s")
    total = len(corpus)
    print(f"\nCompiler: {ok}/{total} exact, {failed} wrong, {errors} could not compile "
          f"({time.perf_counter() - t_all:.0f}s total)")
    return 0 if ok == total else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.exit(asyncio.run(main()))
