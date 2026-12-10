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
      "latest successful login was 30 minutes ago or less and the device used is equal to the new device of the "
      'customer\'s latest device change, which is "D-7". Keep checking the rest.',
      {"not": {"all": [L("f.mins_since_login", "lte", 30), L("f.new_device", "eq", "D-7")]}}, "HOLD",
      "ACCOUNT_TAKEOVER", False),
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


async def main():
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    from app.rule_compiler import RuleCompiler

    show = "--show" in sys.argv
    compiler = RuleCompiler()
    corpus = N.rule_corpus() + EXTRA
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
