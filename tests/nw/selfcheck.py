"""Checks the oracle itself, so we can trust it as the expected answer.

1. The oracle must reproduce the organisers' Night 0 answers exactly.
2. A few values computed by hand from the PDFs must come out of the oracle.
3. Main nights must never have more than one matched rule (they must not depend on assumption A1).

    python tests/nw/selfcheck.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import nights as N  # noqa: E402
from oracle import Oracle  # noqa: E402


def canon(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False)


def run(night):
    plan = night.plan or night.default_plan()
    dropped = {w["seq"] for w in plan if w["k"] == "drop"}
    o = Oracle(night.truth)
    out, multi = {}, []
    for q in sorted(night.events):
        if q in dropped:
            continue
        out[q] = o.process(night.events[q])[1]
        if len(out[q].get("matched_rules", [])) > 1:
            multi.append(q)
    return out, multi


def main():
    bad = 0

    n0 = N.night0()
    got, _ = run(n0)
    for q, (status, body) in n0.expected.items():
        for f in ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts"):
            if canon(got[q].get(f)) != canon(body.get(f)):
                bad += 1
                print(f"NIGHT 0 MISMATCH seq {q} {f}: oracle {got[q].get(f)} | file {body.get(f)}")
    print("oracle vs organisers' Night 0:", "exact match" if not bad else "MISMATCH")

    by = {n.name: n for n in N.all_nights()}
    res = {name: run(n) for name, n in by.items()}

    def val(name, seq, *path):
        cur = res[name][0][seq]
        for p in path:
            cur = cur[p]
        return cur

    hand = [
        # (description, actual, expected by hand from the PDFs)
        ("ledger: A-3 after 10000 bill with exactly 10000", val("ledger", 5, "balance_after"), 0),
        ("ledger: held INTERNAL transfer reserves 95000", val("ledger", 7, "balance_after"), 165000),
        ("ledger: receiver not credited while held", val("ledger", 8, "reason_codes"), ["INSUFFICIENT_FUNDS"]),
        ("ledger: LEGIT credits receiver (95000-500)", val("ledger", 11, "balance_after"), 94500),
        ("ledger: FRAUD releases the hold exactly once", val("ledger", 17, "balance_after"), 0),
        ("ledger: credit into frozen account", val("ledger", 20, "balance_after"), 26000),
        ("ledger: frozen before funds", val("ledger", 23, "reason_codes"), ["ACCOUNT_FROZEN"]),
        ("capacity: third hold of the hour", val("capacity", 4, "reason_codes"), ["HOLD_CAPACITY_EXCEEDED"]),
        ("capacity: matched_rules kept", val("capacity", 4, "matched_rules"), ["CP-1"]),
        ("capacity: 22:59:59 still exceeded", val("capacity", 8, "decision"), "APPROVE"),
        ("capacity: 23:00:00 new hour", val("capacity", 9, "decision"), "HOLD"),
        ("engine: tie broken by id code points", val("engine", 2, "matched_rules"), ["R-10"]),
        ("engine: not over a missing fact", val("engine", 10, "matched_rules"), ["R-NOT"]),
        ("engine: null memo is missing", val("engine", 15, "matched_rules"), ["R-MISS"]),
        ("engine: empty memo is present", val("engine", 16, "matched_rules"), []),
        ("engine: pct with avg 0 = amount*100", val("engine", 8, "facts", "txn.amount_pct_of_monthly_avg"), 5000),
        ("engine: geo_is_home missing on a bill", val("engine", 22, "facts", "txn.geo_is_home"), None),
        ("update: history before the update counts", val("update", 10, "matched_rules"), ["U-2"]),
        ("update: default HOLD", val("update", 13, "reason_codes"), ["NONE"]),
        ("features: card_cnt_5m boundary included", val("features", 18, "facts", "f.card_cnt_5m"), 3),
        ("features: card_cnt_5m boundary excluded", val("features", 19, "facts", "f.card_cnt_5m"), 3),
        ("features: small_card_10m (50,100 not 101)", val("features", 18, "facts", "f.small_card_10m"), 2),
        ("features: senders_15m counts current", val("features", 23, "facts", "f.senders_15m"), 2),
        ("features: cp_senders_30m", val("features", 23, "facts", "f.cp_senders_30m"), 3),
        ("features: payers_60m excludes current", val("features", 23, "facts", "f.payers_60m"), 2),
        ("features: confirmed fraud after verdict", val("features", 25, "facts", "counterparty.confirmed_fraud"), True),
        ("features: cust_amt_60m ignores an unlisted amount on a login", val("features", 25, "facts", "f.cust_amt_60m"), 15000),
        ("features: last_memo null -> missing", val("features", 32, "facts", "f.last_memo"), None),
        ("features: last_memo empty string present", val("features", 33, "facts", "f.last_memo"), ""),
        ("features: failed_logins_60m both ends", val("features", 36, "facts", "f.failed_logins_60m"), 2),
        ("features: failed_logins_60m one second out", val("features", 37, "facts", "f.failed_logins_60m"), 0),
        ("features: agents_90m distinct incl. current", val("features", 38, "facts", "f.agents_90m"), 3),
        ("features: txn.hour after midnight", val("features", 39, "facts", "txn.hour"), 0),
        ("features: first_seen_days calendar", val("features", 40, "facts", "counterparty.first_seen_days"), 1),
        ("features: card_max_120m window edge", val("features", 42, "facts", "f.card_max_120m"), 77),
        ("features: mins since 2nd beneficiary add", val("features", 31, "facts", "counterparty.mins_since_beneficiary_add"), 1),
        ("rush: 21st cash-out has no funds", val("rush", 22, "reason_codes"), ["INSUFFICIENT_FUNDS"]),
        ("rush: 20th cash-out empties the account", val("rush", 21, "balance_after"), 0),
        ("rush: A-2 pays from the credit before it", val("rush", 34, "balance_after"), 0),
        ("rush: 4th hold of the hour", val("rush", 67, "reason_codes"), ["HOLD_CAPACITY_EXCEEDED"]),
        ("ooo: dropped payment is not counted", val("ooo", 10, "facts", "f.out_count_10m"), 6),
    ]
    for desc, actual, want in hand:
        ok = canon(actual) == canon(want)
        bad += not ok
        print(f"  {'ok  ' if ok else 'FAIL'} {desc}: {actual!r}" + ("" if ok else f" (hand: {want!r})"))

    for name, (_, multi) in res.items():
        if multi and name != "assumption":
            bad += 1
            print(f"FAIL {name}: more than one rule matched at seq {multi} (would depend on assumption A1)")
    print("\nSELF-CHECK", "PASSED" if not bad else f"FAILED ({bad})")
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.exit(main())
