"""Scripted test nights for Night Watch, one or more per scoring dimension.

Every rule carries BOTH its spoken English text (what the service receives) and the
ground-truth compiled form (when/then/stop) that the oracle runs. So a mismatch in
live mode means either the engine or the English->rule translation is wrong; in
stub mode (ground-truth rules injected) it can only be the engine.

Rule texts follow Rule Language section 1.7 (digits, quoted open text, fixed outcome words).
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=6))
T0 = datetime(2026, 12, 10, 22, 0, 0, tzinfo=TZ)
_ABSENT = object()
OUT4 = "(transfers, MFS cash-outs, card payments or bill payments)"


def N_ts_before(t):
    return (datetime.fromisoformat(t) - timedelta(seconds=5)).isoformat()


def ts(m, s=0):
    return (T0 + timedelta(minutes=m, seconds=s)).isoformat()


def L(fact, op, value=None):
    return {"fact": fact, "op": op, "value": True if op == "is_missing" else value}


def R(rid, prio, text, when, decision, reason, stop, freeze=False, enabled=True):
    return {
        "id": rid,
        "priority": prio,
        "enabled": enabled,
        "text": text,
        "when": when,
        "then": {"decision": decision, "reason": reason, "freeze": freeze},
        "stop": stop,
    }


def RS(version, rules, default=("APPROVE", "NONE")):
    return {"version": version, "default": {"decision": default[0], "reason": default[1]}, "rules": rules}


def wire(rs):
    """What the grader sends: only version, default, id, priority, enabled, text."""
    return {
        "version": rs["version"],
        "default": rs["default"],
        "rules": [{k: r[k] for k in ("id", "priority", "enabled", "text")} for r in rs["rules"]],
    }


class Night:
    def __init__(self, name, dim, accounts, ruleset, cap=5, note=""):
        """accounts: list of (n, balance, customer_overrides). Customer C-n owns account A-n."""
        self.name, self.dim, self.note = name, dim, note
        self.sid = "T-" + name
        self.events = {}
        self.truth = {ruleset["version"]: ruleset}
        self.plan = None
        self.cust = {}
        self.expected = None  # only for nights whose expected answers come from a file
        for n, _bal, over in accounts:
            c = {
                "id": f"C-{n}",
                "segment": "SALARIED",
                "age_band": "26-35",
                "avg_monthly_out": 30000,
                "home_geo": "Dhaka",
                "account_age_days": 900,
                "last_active_days": 1,
            }
            c.update(over or {})
            self.cust[n] = c
        cfg = {
            "night_start": ts(0),
            "night_end": ts(360),
            "hold_capacity_per_hour": cap,
            "gap_timeout_ms": 1500,
            "accounts": [{"account_id": f"A-{n}", "customer_id": f"C-{n}", "balance": b} for n, b, _ in accounts],
            "rules": wire(ruleset),
        }
        self._add("SESSION_START", 0, 0, config=cfg)

    def _add(self, typ, m, s=0, **fields):
        seq = len(self.events) + 1
        ev = {"session_id": self.sid, "seq": seq, "type": typ, "ts": ts(m, s), "received_at": ts(m, s + 2)}
        ev.update(fields)
        if seq > 1:
            assert ev["ts"] > self.events[seq - 1]["ts"], f"{self.name}: ts must increase at seq {seq}"
        self.events[seq] = ev
        return seq

    def _money(self, typ, m, s, c, amount, **fields):
        return self._add(typ, m, s, customer=copy.deepcopy(self.cust[c]), account_id=f"A-{c}", amount=amount, **fields)

    def transfer(self, m, c, amount, cp="X-1", s=0, rail="NPSB", first_seen=None, memo=_ABSENT, device=None,
                 geo=None, bank="Other Bank", name="Payee", **extra):
        f = {
            "rail": rail,
            "device_id": device or f"D-{c}",
            "geo": geo or self.cust[c]["home_geo"],
            "counterparty": {"account_id": cp, "bank": bank, "name": name, "first_seen": first_seen},
        }
        if memo is not _ABSENT:
            f["memo"] = memo
        f.update(extra)
        return self._money("TRANSFER", m, s, c, amount, **f)

    def cashout(self, m, c, amount, agent="AG-1", s=0, geo=None, memo=_ABSENT, **extra):
        f = {"agent_id": agent, "geo": geo or self.cust[c]["home_geo"]}
        if memo is not _ABSENT:
            f["memo"] = memo
        f.update(extra)
        return self._money("MFS_CASHOUT", m, s, c, amount, **f)

    def card(self, m, c, amount, card=None, s=0, cat="GROCERY", country="BD", mode="POS", merchant="M-1"):
        return self._money("CARD_TXN", m, s, c, amount, card_id=card or f"K-{c}",
                           merchant={"id": merchant, "category": cat, "country": country}, entry_mode=mode)

    def bill(self, m, c, amount, cat="ELECTRICITY", s=0):
        return self._money("BILL_PAY", m, s, c, amount, biller_category=cat)

    def salary(self, m, c, amount, s=0):
        return self._money("SALARY_CREDIT", m, s, c, amount, source="Byte Garments Ltd")

    def remit(self, m, c, amount, s=0):
        return self._money("REMITTANCE_IN", m, s, c, amount, source_country="AE")

    def login(self, m, c, ok, device=None, geo=None, s=0, **extra):
        return self._add("LOGIN", m, s, customer=copy.deepcopy(self.cust[c]), device_id=device or f"D-{c}",
                         geo=geo or self.cust[c]["home_geo"], success=ok, **extra)

    def sim(self, m, c, s=0):
        return self._add("SIM_SWAP", m, s, customer=copy.deepcopy(self.cust[c]))

    def devchg(self, m, c, old, new, s=0):
        return self._add("DEVICE_CHANGE", m, s, customer=copy.deepcopy(self.cust[c]), old_device_id=old,
                         new_device_id=new)

    def reset(self, m, c, method, device=None, s=0):
        return self._add("PASSWORD_RESET", m, s, customer=copy.deepcopy(self.cust[c]),
                         device_id=device or f"D-{c}", method=method)

    def benadd(self, m, c, acct, s=0):
        return self._add("BENEFICIARY_ADD", m, s, customer=copy.deepcopy(self.cust[c]),
                         beneficiary={"account_id": acct, "bank": "Other Bank", "name": "Saved Payee"})

    def verdict(self, m, ref, v, s=0):
        return self._add("ANALYST_VERDICT", m, s, ref_seq=ref, verdict=v)

    def update(self, m, ruleset, s=0):
        self.truth[ruleset["version"]] = ruleset
        return self._add("RULES_UPDATE", m, s, rules=wire(ruleset))

    def end(self, m, s=0):
        return self._add("SESSION_END", m, s)

    def default_plan(self):
        return [{"k": "seq", "seq": q} for q in sorted(self.events)]


# --------------------------------------------------------------------------- Night 0
N0_WHEN_ATO02 = {"all": [
    L("f.mins_since_sim_swap", "lte", 60),
    L("counterparty.is_new", "eq", True),
    {"any": [L("event.amount", "gte", 50000), L("f.out_count_10m", "gte", 1)]},
]}
N0_WHEN_ATO03 = {"all": [L("f.failed_logins_45m", "gte", 2), L("f.mins_since_sim_swap", "lte", 60)]}


def night0():
    """The organisers' practice night, replayed exactly as delivered, expected bodies from the file."""
    path = Path(__file__).resolve().parent.parent / "fixtures" / "Night_Watch_Night_0.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    n = Night.__new__(Night)
    n.name, n.dim, n.note = "night0", "Night 0 (official)", "expected answers come from the organisers' file"
    n.events, n.expected, n.truth, n.cust = {}, {}, {}, {}
    plan, block = [], None
    for d in data["deliveries"]:
        ev = d["event"]
        n.events[ev["seq"]] = ev
        n.expected[ev["seq"]] = (d["status"], d["body"])
        if d["wave"] == "ooo":
            if block is None or block["block"] != d.get("block"):
                block = {"k": "ooo", "order": [], "block": d.get("block")}
                plan.append(block)
            block["order"].append(ev["seq"])
        else:
            block = None
            plan.append({"k": "seq", "seq": ev["seq"]})
    for w in data.get("waves", []):  # the file lists the real send order of each ooo wave
        for b in plan:
            if b["k"] == "ooo" and sorted(b["order"]) == sorted(w["order"]):
                b["order"] = list(w["order"])
    n.sid = n.events[1]["session_id"]
    n.plan = plan
    r1 = n.events[1]["config"]["rules"]
    r2 = n.events[5]["rules"]
    n.truth["R-1"] = RS("R-1", [R("R-ATO-02", 10, r1["rules"][0]["text"], N0_WHEN_ATO02, "DECLINE",
                                  "ACCOUNT_TAKEOVER", True, freeze=True)])
    n.truth["R-2"] = RS("R-2", [
        R("R-ATO-02", 10, r2["rules"][0]["text"], N0_WHEN_ATO02, "DECLINE", "ACCOUNT_TAKEOVER", True, freeze=True),
        R("R-ATO-03", 20, r2["rules"][1]["text"], N0_WHEN_ATO03, "HOLD", "ACCOUNT_TAKEOVER", False),
    ])
    return n


# --------------------------------------------------------------------------- Ledger
def ledger():
    rs = RS("LG-1", [
        R("LG-1", 10, "If the amount is 90000 Taka or more, hold it for the analysts as mule activity, and keep "
          "checking the rest.", L("event.amount", "gte", 90000), "HOLD", "MULE_ACTIVITY", False),
        R("LG-2", 20, 'Decline it as a social engineering scam and freeze the account when the memo contains any '
          'of these, ignoring case: "lottery", "পুরস্কার". Once that matches, don\'t check any further rules.',
          L("event.memo", "contains_any", ["lottery", "পুরস্কার"]), "DECLINE", "SOCIAL_ENGINEERING_SCAM", True,
          freeze=True),
    ])
    n = Night("ledger", "Ledger", [(1, 300000, None), (2, 5000, None), (3, 0, None)], rs, cap=10)
    n.salary(1, 2, 20000)                                   # A-2 25000
    n.transfer(2, 1, 30000, cp="X-9")                        # A-1 270000
    n.transfer(3, 1, 10000, cp="A-3", rail="INTERNAL", bank="Byte City Bank")   # A-1 260000, A-3 10000
    n.bill(4, 3, 10000)                                      # balance == amount -> APPROVE, A-3 0
    n.bill(5, 3, 1)                                          # INSUFFICIENT_FUNDS
    h_int = n.transfer(6, 1, 95000, cp="A-3", rail="INTERNAL", bank="Byte City Bank")  # HOLD, A-1 165000, A-3 still 0
    n.card(7, 3, 500)                                        # INSUFFICIENT (held transfer not credited)
    h_ext = n.transfer(8, 1, 100000, cp="X-9")               # HOLD, A-1 65000
    n.verdict(9, h_int, "LEGIT")                             # captured, A-3 95000
    n.card(10, 3, 500)                                       # APPROVE 94500
    n.verdict(11, h_ext, "FRAUD")                            # released, A-1 165000
    n.verdict(12, h_ext, "FRAUD")                            # repeated: nothing
    n.verdict(13, 3, "LEGIT")                                # on an APPROVE: nothing
    n.verdict(14, 99, "FRAUD")                               # future / unknown seq: nothing
    n.verdict(15, 2, "FRAUD")                                # on a salary credit: nothing
    n.bill(16, 1, 165000)                                    # exactly the released balance -> 0
    n.remit(17, 1, 50000)                                    # 50000
    n.transfer(18, 2, 1000, memo="You won the LOTTERY prize")  # DECLINE + FREEZE A-2 (25000)
    n.salary(19, 2, 1000)                                    # credit into frozen account: 26000
    n.bill(20, 2, 100)                                       # ACCOUNT_FROZEN
    n.transfer(21, 1, 1000, cp="A-2", rail="INTERNAL", bank="Byte City Bank")  # A-1 49000, A-2 27000
    n.cashout(22, 2, 90000)                                  # frozen is checked before funds
    n.transfer(23, 3, 200, memo="পুরস্কার জিতেছেন")           # Bangla memo -> DECLINE + FREEZE A-3
    n.end(24)
    return n


# --------------------------------------------------------------------------- Hold capacity
def capacity():
    rs = RS("CP-1", [R("CP-1", 10, "Hold it for the analysts as an account takeover when the amount is at least "
                       "1000 Taka, and keep checking the rest.", L("event.amount", "gte", 1000), "HOLD",
                       "ACCOUNT_TAKEOVER", False)])
    n = Night("capacity", "Rule engine", [(1, 1000000, None)], rs, cap=2)
    h1 = n.transfer(10, 1, 5000)          # HOLD 1/2
    n.transfer(20, 1, 5000)               # HOLD 2/2
    n.transfer(30, 1, 5000)               # APPROVE HOLD_CAPACITY_EXCEEDED, matched_rules stays
    n.verdict(40, h1, "FRAUD")            # release: capacity does NOT come back
    n.transfer(50, 1, 5000)               # still exceeded
    n.bill(55, 1, 500)                    # no rule -> default APPROVE NONE
    n.transfer(59, 1, 5000, s=59)         # 22:59:59 still hour 22 -> exceeded
    n.transfer(60, 1, 5000)               # 23:00:00 new hour -> HOLD
    n.transfer(70, 1, 5000)               # HOLD 2/2
    n.transfer(80, 1, 5000)               # exceeded
    n.end(90)
    return n


# --------------------------------------------------------------------------- Rule engine semantics
def engine():
    rules = [
        R("R-DIS", 1, "If the amount is 1 Taka or more, decline it as card testing, freeze the account, and don't "
          "check any further rules.", L("event.amount", "gte", 1), "DECLINE", "CARD_TESTING", True, freeze=True,
          enabled=False),
        R("R-10", 5, 'Approve it with no fraud reason when the biller category is one of "ELECTRICITY", "GAS", and '
          "don't check any further rules.", L("event.biller_category", "in", ["ELECTRICITY", "GAS"]), "APPROVE",
          "NONE", True),
        R("R-9", 5, "If the amount is 400000 Taka or more, decline it as mule activity, and don't check any further "
          "rules.", L("event.amount", "gte", 400000), "DECLINE", "MULE_ACTIVITY", True),
        R("R-ELD", 20, "If the transfer is sent by RTGS and the customer is an elderly customer, hold it for the "
          "analysts as a social engineering scam, and don't check any further rules.",
          {"all": [L("event.rail", "eq", "RTGS"), L("event.customer.segment", "eq", "ELDERLY")]}, "HOLD",
          "SOCIAL_ENGINEERING_SCAM", True),
        R("R-PCT", 30, "If the customer is aged 60 or more and the amount is 500 or more as a percentage of the "
          "customer's average monthly outgoing amount, hold it for the analysts as a social engineering scam, and "
          "don't check any further rules.",
          {"all": [L("event.customer.age_band", "eq", "60+"), L("txn.amount_pct_of_monthly_avg", "gte", 500)]},
          "HOLD", "SOCIAL_ENGINEERING_SCAM", True),
        R("R-NEQ", 40, 'If the payee\'s bank is not equal to "Byte City Bank" and the amount is less than 100 Taka, '
          "hold it for the analysts as card testing, and don't check any further rules.",
          {"all": [L("event.counterparty.bank", "neq", "Byte City Bank"), L("event.amount", "lt", 100)]}, "HOLD",
          "CARD_TESTING", True),
        R("R-NOT", 50, "Hold it for the analysts as card testing when both of these are true: the amount is equal "
          'to 4242 Taka, and it is not the case that the merchant\'s country is one of these: "BD". Don\'t check '
          "any further rules after that.",
          {"all": [L("event.amount", "eq", 4242), {"not": L("event.merchant.country", "in", ["BD"])}]}, "HOLD",
          "CARD_TESTING", True),
        R("R-TYPE", 60, "If whether the payee is new equals the number 1, decline it as an account takeover, freeze "
          "the account, and don't check any further rules.", L("counterparty.is_new", "eq", 1), "DECLINE",
          "ACCOUNT_TAKEOVER", True, freeze=True),
        R("R-UNK", 70, "If the customer's risk score is 80 or more, decline it as an account takeover, and don't "
          "check any further rules.", L("f.unknown_risk_score", "gte", 80), "DECLINE", "ACCOUNT_TAKEOVER", True),
        R("R-MISS", 80, "If the memo is missing or null and the amount is equal to 7777 Taka, hold it for the "
          "analysts as an account takeover, and don't check any further rules.",
          {"all": [L("event.memo", "is_missing"), L("event.amount", "eq", 7777)]}, "HOLD", "ACCOUNT_TAKEOVER", True),
        R("R-STR", 90, 'If the amount is equal to the string "7000", decline it as mule activity, and don\'t check '
          "any further rules.", L("event.amount", "eq", "7000"), "DECLINE", "MULE_ACTIVITY", True),
        R("R-NIN", 100, 'If the merchant\'s category is none of these: "GROCERY", "PHARMACY" and the card was used '
          "online, decline it as card testing, freeze the account, and don't check any further rules.",
          {"all": [L("event.merchant.category", "not_in", ["GROCERY", "PHARMACY"]),
                   L("event.entry_mode", "eq", "ONLINE")]}, "DECLINE", "CARD_TESTING", True, freeze=True),
        R("R-HOUR", 110, "If the hour on the Dhaka clock when it happened is 23 or more and whether it was made "
          "from the customer's home district is false, hold it for the analysts as an account takeover, and don't "
          "check any further rules.",
          {"all": [L("txn.hour", "gte", 23), L("txn.geo_is_home", "eq", False)]}, "HOLD", "ACCOUNT_TAKEOVER", True),
        R("R-EMPTY", 120, "If the rail is one of an empty list of values, which is never true, decline it as mule "
          "activity and keep checking the rest.", L("event.rail", "in", []), "DECLINE", "MULE_ACTIVITY", False),
    ]
    n = Night("engine", "Rule engine", [
        (1, 5000000, None),
        (2, 5000000, {"segment": "ELDERLY", "age_band": "60+", "home_geo": "Sylhet", "avg_monthly_out": 10000}),
        (3, 5000000, {"segment": "STUDENT", "age_band": "18-25", "home_geo": "Rajshahi", "avg_monthly_out": 0}),
    ], RS("EN-1", rules), cap=50)
    n.bill(1, 1, 450000, cat="ELECTRICITY")        # R-10 and R-9 tie on priority; "R-10" < "R-9" -> APPROVE [R-10]
    n.bill(2, 1, 450000, cat="electricity")        # case-sensitive -> R-9 DECLINE, no freeze
    n.bill(3, 1, 50, cat="WATER")                  # neq on a missing fact is false -> default
    n.transfer(4, 2, 20000, rail="RTGS")           # R-ELD HOLD
    n.transfer(5, 2, 50000)                        # 500% -> R-PCT HOLD
    n.transfer(6, 2, 49999)                        # 499% -> default
    n.transfer(7, 3, 50)                           # R-NEQ HOLD (avg 0 -> pct = amount*100)
    n.transfer(8, 3, 50, cp="A-1", rail="INTERNAL", bank="Byte City Bank")   # default, credits A-1
    n.transfer(9, 1, 4242)                         # not(in) over a missing fact is true -> R-NOT HOLD
    n.card(10, 1, 4242, country="BD")              # default
    n.card(11, 1, 4242, country="US")              # R-NOT HOLD
    n.transfer(12, 1, 1000, risk_score=99)         # unlisted field must be ignored; bool is not the number 1
    n.transfer(13, 1, 7777)                        # memo absent -> R-MISS HOLD
    n.transfer(14, 1, 7777, memo=None)             # memo null -> R-MISS HOLD
    n.transfer(15, 1, 7777, memo="")               # empty string is present -> default
    n.cashout(16, 1, 7000)                         # number 7000 is not the string "7000"
    n.card(17, 3, 300, cat="ELECTRONICS", mode="ONLINE")   # R-NIN DECLINE + FREEZE A-3
    n.card(18, 3, 10)                              # ACCOUNT_FROZEN
    n.cashout(61, 1, 2000, geo="Chattogram")       # 23:01 away from home -> R-HOUR HOLD
    n.cashout(62, 1, 2000, geo="Dhaka")            # at home -> default
    n.bill(63, 1, 2000, cat="WATER")               # no geo -> geo_is_home missing -> default
    n._money("CARD_TXN", 63, 30, 1, 2000, card_id="K-1", entry_mode="POS",
             merchant={"id": "M-1", "category": "GROCERY", "country": "BD"}, geo="Chattogram")  # unlisted geo: ignored
    n.card(64, 2, 300, cat="grocery", mode="ONLINE")       # "grocery" is none of the list -> DECLINE + FREEZE A-2
    n.end(65)
    return n


# --------------------------------------------------------------------------- Rules update mid-night
def update():
    cnt = L("f.out_count_10m", "gte", 3)
    v1 = RS("UP-1", [R("U-1", 10, f"If the account has already sent 3 or more outgoing payments {OUT4} in the 10 "
                       "minutes before this one, hold it for the analysts as mule activity, and keep checking the "
                       "rest.", cnt, "HOLD", "MULE_ACTIVITY", False)])
    v2 = RS("UP-2", [
        R("U-1", 10, "Hold it for the analysts as mule activity when this account already made at least 3 outgoing "
          "payments (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one, "
          "and keep checking the rest.", cnt, "HOLD", "MULE_ACTIVITY", False),
        R("U-2", 20, "If the customer has failed to log in 2 or more times in the 30 minutes before this event, "
          "decline it as an account takeover, freeze the account, and don't check any further rules.",
          L("f.failed_logins_30m", "gte", 2), "DECLINE", "ACCOUNT_TAKEOVER", True, freeze=True),
    ])
    v3 = RS("UP-3", [R("U-3", 10, "If the amount is 1 Taka or more, decline it as mule activity, and don't check "
                       "any further rules.", L("event.amount", "gte", 1), "DECLINE", "MULE_ACTIVITY", True,
                       enabled=False)], default=("HOLD", "NONE"))
    n = Night("update", "Rule engine", [(1, 100000, None), (2, 100000, None)], v1, cap=5)
    n.login(1, 1, False)
    n.login(2, 1, False)
    n.bill(3, 1, 100)
    n.bill(4, 1, 100)
    n.bill(5, 1, 100)                 # 2 earlier -> default
    held = n.bill(6, 1, 100)          # 3 earlier -> HOLD
    upd = n.update(10, v2)
    n.transfer(11, 2, 500)            # both new facts echoed, both 0
    n.bill(20, 1, 100)                # failed logins from BEFORE the update count -> DECLINE + FREEZE
    n.bill(21, 1, 100)                # ACCOUNT_FROZEN
    n.update(30, v3)
    n.transfer(31, 2, 500)            # default HOLD with ["NONE"], no rule matched
    n.salary(32, 2, 1000)
    end = n.end(40)
    n.plan = n.default_plan()[:-1] + [
        {"k": "dup", "seq": held},    # the old answer, although the rules changed twice since
        {"k": "dup", "seq": upd},
        {"k": "seq", "seq": end},
        {"k": "dup", "seq": end},
    ]
    return n


# --------------------------------------------------------------------------- All 49 features + 8 built-ins
def _never(rid, prio, leaves):
    """A rule that can never match (amount guard) but makes the engine echo all its facts."""
    listed = "; ".join(t for t, _ in leaves)
    text = ("Hold it for the analysts as mule activity when both of these are true: the amount is 900000000 Taka "
            f"or more, and any one of these is true: {listed}. Keep checking the rest.")
    when = {"all": [L("event.amount", "gte", 900000000), {"any": [leaf for _, leaf in leaves]}]}
    return R(rid, prio, text, when, "HOLD", "MULE_ACTIVITY", False)


def feature_rules():
    cnt = [(f"the account has already sent 500 or more outgoing payments {OUT4} in the {w} minutes before this one",
            L("f.out_cnt_60m" if w == 60 else f"f.out_count_{w}m", "gte", 500)) for w in (10, 15, 20, 25, 30, 60)]
    sums = [(f"the total amount of the outgoing payments {OUT4} from the same account in the {w} minutes before "
             "this one, not counting this one, is 5000 Taka or more", L(f"f.out_sum_{w}m", "gte", 5000))
            for w in (15, 30, 60, 90)]
    sums += [
        (f"the total amount of the outgoing payments {OUT4} from the same account in the 30 minutes before this "
         "one, counting this one as well, is 5000 Taka or more", L("f.out_sum_30m_inc", "gte", 5000)),
        (f"the latest earlier outgoing payment {OUT4} from the same account was 3 minutes ago or less",
         L("f.mins_since_out", "lte", 3)),
    ]
    xfer = [
        ("the total amount of the earlier transfers from the same account to payees the customer had never paid "
         "before, in the 90 minutes before this one, is 5000 Taka or more", L("f.out_new_sum_90m", "gte", 5000)),
        ("the largest amount among the earlier transfers from the same account in the 60 minutes before this one is "
         "5000 Taka or more", L("f.tr_max_60m", "gte", 5000)),
        ('the memo of the latest earlier transfer from the same account contains any of these, ignoring case: '
         '"rent"', L("f.last_memo", "contains_any", ["rent"])),
        ('the memo of the latest earlier transfer or MFS cash-out from the same account contains any of these, '
         'ignoring case: "cash"', L("f.last_out_memo", "contains_any", ["cash"])),
        ("the number of different sending accounts among the transfers to the same payee account in the 15 minutes "
         "before this one, counting this one, is 2 or more", L("f.senders_15m", "gte", 2)),
        ("the number of different sending accounts among the transfers to the same payee account in the 30 minutes "
         "before this one, counting this one, is 2 or more", L("f.cp_senders_30m", "gte", 2)),
        ("the number of different sending accounts among the transfers to the same payee account in the 60 minutes "
         "before this one, counting this one, is 2 or more", L("f.senders_to_cp_60m", "gte", 2)),
        ("the number of different sending accounts among the earlier transfers to the same payee account in the 60 "
         "minutes before this one, not counting this one, is 2 or more", L("f.payers_60m", "gte", 2)),
    ]
    built = [
        ("what the customer could still spend from the account just before this event is less than 5 Taka",
         L("account.balance", "lt", 5)),
        ("the hour on the Dhaka clock when it happened is 3 or less", L("txn.hour", "lte", 3)),
        ("whether it was made from the customer's home district is false", L("txn.geo_is_home", "eq", False)),
        ("the amount as a percentage of the customer's average monthly outgoing amount is 300 or more",
         L("txn.amount_pct_of_monthly_avg", "gte", 300)),
        ("it's a transfer to a payee this customer has never paid before", L("counterparty.is_new", "eq", True)),
        ("the customer first paid this payee 30 days ago or less", L("counterparty.first_seen_days", "lte", 30)),
        ("the bank's analysts have confirmed this payee as a fraudster", L("counterparty.confirmed_fraud", "eq", True)),
        ("the customer last added this payee as a beneficiary 15 minutes ago or less",
         L("counterparty.mins_since_beneficiary_add", "lte", 15)),
    ]
    auth = [(f"the customer has failed to log in 2 or more times in the {w} minutes before this event",
             L("f.failed_25m" if w == 25 else f"f.failed_logins_{w}m", "gte", 2)) for w in (20, 25, 30, 45, 60)]
    auth += [
        ("the customer's latest failed login was 5 minutes ago or less", L("f.mins_since_fail", "lte", 5)),
        ("the customer's latest successful login was 5 minutes ago or less", L("f.mins_since_login", "lte", 5)),
        ("the number of different devices among the customer's logins in the 60 minutes before this event is 2 or "
         "more", L("f.devices_60m", "gte", 2)),
        ("the customer's latest device change was 30 minutes ago or less", L("f.mins_since_device_change", "lte", 30)),
        ('the new device of the customer\'s latest device change is equal to "D-7"', L("f.new_device", "eq", "D-7")),
        ('the method of the customer\'s latest password reset is one of these: "CALL_CENTER"',
         L("f.last_reset_method", "in", ["CALL_CENTER"])),
        ("the customer's latest password reset was 30 minutes ago or less", L("f.mins_since_reset", "lte", 30)),
        ("the customer's latest SIM swap was 30 minutes ago or less", L("f.mins_since_sim_swap", "lte", 30)),
    ]
    cardr = [(f"the same card made 3 or more card payments in the {w} minutes before this one", L(k, "gte", 3))
             for w, k in ((5, "f.card_cnt_5m"), (10, "f.card_count_10m"), (15, "f.card_txn_15m"), (30, "f.card_30m"))]
    cardr += [
        ("the same card made 2 or more card payments of 100 Taka or less in the 10 minutes before this one",
         L("f.small_card_10m", "gte", 2)),
        ("the largest card payment on the same card in the 30 minutes before this one, not counting this one, is "
         "3000 Taka or more", L("f.card_max_30m", "gte", 3000)),
        ("the largest card payment on the same card in the 120 minutes before this one, counting this one, is 3000 "
         "Taka or more", L("f.card_max_120m", "gte", 3000)),
    ]
    cash = [
        ("the number of different MFS agents among the MFS cash-outs from the same account in the 90 minutes "
         "before this one, counting this one, is 3 or more", L("f.agents_90m", "gte", 3)),
        ("the customer made 2 or more MFS cash-outs in the 60 minutes before this one", L("f.cash_count_60m", "gte", 2)),
        ("the account made 2 or more MFS cash-outs in the 10 minutes before this one", L("f.cashouts_10m", "gte", 2)),
        ("the largest MFS cash-out from the same account in the 45 minutes before this one is 5000 Taka or more",
         L("f.cash_max_45m", "gte", 5000)),
        ("the account paid 2 or more bills in the 20 minutes before this one", L("f.bills_20m", "gte", 2)),
    ]
    dev = [
        ("the number of different customers among the logins or transfers on the same device in the 60 minutes "
         "before this event is 2 or more", L("f.dev_people_60m", "gte", 2)),
        ("the same device made 2 or more transfers or MFS cash-outs of 10000 Taka or more in the 60 minutes before "
         "this event", L("f.dev_big_60m", "gte", 2)),
        ("the same device had 2 or more failed logins in the 30 minutes before this event",
         L("f.dev_fail_30m", "gte", 2)),
        ("the total amount of the customer's transfers or logins in the 60 minutes before this event is 5000 Taka "
         "or more", L("f.cust_amt_60m", "gte", 5000)),
    ]
    groups = [("F-CNT", cnt), ("F-SUM", sums), ("F-XFER", xfer), ("F-BUILT", built), ("F-AUTH", auth),
              ("F-CARD", cardr), ("F-CASH", cash), ("F-DEV", dev)]
    return RS("FT-1", [_never(rid, 10 * (i + 1), leaves) for i, (rid, leaves) in enumerate(groups)])


def features():
    n = Night("features", "Facts & features", [
        (1, 50000000, None),
        (2, 50000000, {"home_geo": "Sylhet", "avg_monthly_out": 0}),
        (3, 50000000, None),
    ], feature_rules(), cap=5)
    n.login(1, 1, False, device="D-1")
    n.login(2, 1, False, device="D-9")
    n.login(3, 2, True, device="D-9", amount=777)          # unlisted amount on a login: must be ignored
    n.login(4, 1, True, device="D-1")
    n.sim(5, 1)
    n.devchg(6, 1, "D-1", "D-7")
    n.reset(7, 1, "CALL_CENTER", device="D-7")
    n.benadd(8, 1, "X-50")
    t9 = n.transfer(9, 1, 12000, cp="X-50", device="D-9", memo="rent")
    n.transfer(10, 2, 15000, cp="X-50", device="D-9", first_seen="2026-12-01", memo=None, geo="Dhaka")
    n.cashout(11, 1, 5000, agent="AG-1", memo="cash")
    n.cashout(12, 1, 7000, agent="AG-2")
    n.card(13, 1, 50)
    n.card(13, 1, 100, s=30)
    n.card(14, 1, 101)
    n.bill(15, 1, 2000)
    n.card(18, 1, 3000)                                    # 13:00 is exactly 5 minutes back: included
    n.card(18, 1, 20, s=1)                                 # 13:00 now 5 min 1 s back: excluded
    n.bill(19, 1, 300, cat="GAS")
    n.transfer(24, 1, 20000, cp="X-50", device="D-7", memo="ভাড়া")
    n.login(25, 3, False, device="D-9")
    n.transfer(39, 3, 900, cp="X-50", device="D-9", first_seen="2026-12-10")
    n.verdict(40, t9, "FRAUD")                             # X-50 becomes a confirmed fraudster
    n.transfer(41, 2, 1000, cp="X-50", device="D-2", first_seen="2026-12-01")
    n.cashout(42, 1, 9000, agent="AG-1", geo="Chattogram")
    n.sim(43, 1)
    n.reset(44, 1, "SMS_OTP")
    n.devchg(45, 1, "D-7", "D-8")
    n.benadd(46, 1, "X-50")
    n.transfer(47, 1, 500, cp="X-50", device="D-8", memo=None)
    n.transfer(48, 1, 600, cp="X-51", device="D-8", memo="")   # latest transfer before it has a null memo
    n.bill(49, 1, 100)                                         # latest transfer memo is "" (present)
    n.card(50, 2, 10, card="K-1")                              # another customer, same card id
    n.salary(55, 1, 1000)
    n.bill(61, 1, 100)                                         # failed logins at 1 and 2: both inside 60 min
    n.bill(62, 1, 100, s=1)                                    # both outside by one second
    n.cashout(102, 1, 100, agent="AG-3")                       # agents in [12,102]: AG-2, AG-1, AG-3
    n.card(125, 1, 77)                                         # 00:05 next day: txn.hour 0
    n.transfer(126, 1, 100, cp="X-50", first_seen="2026-12-10", device="D-8")   # first paid 1 calendar day ago
    n.card(133, 1, 5)                                          # 13:00 exactly 120 minutes back
    n.card(138, 1, 5, s=2)                                     # 3000 at 18:00 just outside 120 minutes
    n.end(140)
    return n


# --------------------------------------------------------------------------- Out of order, gaps, duplicates
def ooo():
    rs = RS("OO-1", [R("OO-1", 10, f"If the account has already sent 2 or more outgoing payments {OUT4} in the 10 "
                       "minutes before this one, hold it for the analysts as mule activity, and keep checking the "
                       "rest.", L("f.out_count_10m", "gte", 2), "HOLD", "MULE_ACTIVITY", False)])
    n = Night("ooo", "Out-of-order handling", [(1, 10000, None)], rs, cap=4)
    n.bill(1, 1, 100)       # 2
    n.bill(2, 1, 100)       # 3
    n.bill(3, 1, 100)       # 4
    n.login(4, 1, True)     # 5
    n.bill(5, 1, 100)       # 6
    n.bill(6, 1, 100)       # 7
    n.bill(7, 1, 100)       # 8
    n.bill(8, 1, 100)       # 9  dropped
    n.bill(9, 1, 100)       # 10
    n.bill(10, 1, 100)      # 11
    n.bill(11, 1, 100)      # 12
    n.salary(12, 1, 5000)   # 13 dropped
    n.bill(13, 1, 100)      # 14
    n.bill(14, 1, 100)      # 15
    n.end(15)               # 16
    n.plan = [
        {"k": "seq", "seq": 1}, {"k": "seq", "seq": 2},
        {"k": "ooo", "order": [4, 3]},
        {"k": "ooo", "order": [7, 7, 5, 6]},          # a duplicate arrives while its original is still waiting
        {"k": "dup", "seq": 6},
        {"k": "seq", "seq": 8},
        {"k": "drop", "seq": 9},
        {"k": "seq", "seq": 10},                      # answered after the gap timeout, as if 9 never happened
        {"k": "late", "seq": 9},                      # 409 STALE_SEQ
        {"k": "ooo", "order": [12, 11]},
        {"k": "mismatch", "seq": 10, "patch": {"amount": 99999}},
        {"k": "dup", "seq": 10},
        {"k": "dup", "seq": 4},
        {"k": "drop", "seq": 13},
        {"k": "ooo", "order": [15, 14]},              # out of order AND behind a lost event
        {"k": "late", "seq": 13},
        {"k": "dup", "seq": 1},
        {"k": "seq", "seq": 16},
        {"k": "dup", "seq": 16},
    ]
    return n


# --------------------------------------------------------------------------- Rush hour
def rush():
    rs = RS("RU-1", [
        R("RU-1", 10, "If the amount is 20000 Taka or more, hold it for the analysts as mule activity, and keep "
          "checking the rest.", L("event.amount", "gte", 20000), "HOLD", "MULE_ACTIVITY", False),
        R("RU-2", 20, f"If the account has already sent 500 or more outgoing payments {OUT4} in the 10 minutes "
          "before this one, decline it as mule activity and keep checking the rest.",
          L("f.out_count_10m", "gte", 500), "DECLINE", "MULE_ACTIVITY", False),
    ])
    n = Night("rush", "Concurrency", [(1, 100000, None), (2, 0, None)], rs, cap=3)
    a = [n.cashout(1, 1, 5000, s=i) for i in range(30)]        # 20 fit, then 10 INSUFFICIENT_FUNDS
    sal = n.salary(2, 1, 200000)
    b = []
    for i in range(15):                                        # A-2 can pay only if its credit is applied first
        b.append(n.transfer(3, 1, 10000, cp="A-2", rail="INTERNAL", bank="Byte City Bank", s=2 * i))
        b.append(n.bill(3, 2, 10000, s=2 * i + 1))
    sal2 = n.salary(4, 1, 500000)
    c = [n.transfer(5, 1, 20000, s=i) for i in range(10)]      # 3 final HOLDs, then HOLD_CAPACITY_EXCEEDED
    end = n.end(6)
    n.plan = [{"k": "seq", "seq": 1}, {"k": "rush", "seqs": a}, {"k": "seq", "seq": sal}, {"k": "rush", "seqs": b},
              {"k": "seq", "seq": sal2}, {"k": "rush", "seqs": c}, {"k": "seq", "seq": end}]
    return n


# --------------------------------------------------------------------------- Isolation (two nights, same ids)
def _iso_rules():
    return RS("IS-1", [
        R("I-1", 10, 'If the memo contains any of these, ignoring case: "otp", decline it as a social engineering '
          "scam, freeze the account, and don't check any further rules.", L("event.memo", "contains_any", ["otp"]),
          "DECLINE", "SOCIAL_ENGINEERING_SCAM", True, freeze=True),
        R("I-2", 20, "If the bank's analysts have confirmed this payee as a fraudster, decline it as mule activity "
          "and don't check any further rules.", L("counterparty.confirmed_fraud", "eq", True), "DECLINE",
          "MULE_ACTIVITY", True),
        R("I-3", 30, "If the amount is 30000 Taka or more, hold it for the analysts as an account takeover, and "
          "keep checking the rest.", L("event.amount", "gte", 30000), "HOLD", "ACCOUNT_TAKEOVER", False),
        R("I-4", 40, f"If the account has already sent 500 or more outgoing payments {OUT4} in the 60 minutes "
          "before this one, hold it for the analysts as mule activity and keep checking the rest.",
          L("f.out_cnt_60m", "gte", 500), "HOLD", "MULE_ACTIVITY", False),
    ])


def iso_a():
    n = Night("iso_a", "Isolation", [(1, 100000, None), (2, 200000, None)], _iso_rules(), cap=1)
    t = n.transfer(1, 1, 1000, cp="X-1")
    n.transfer(2, 1, 1000, cp="X-2", memo="share the OTP now")   # DECLINE + FREEZE A-1
    n.bill(3, 1, 100)                                            # ACCOUNT_FROZEN
    n.verdict(4, t, "FRAUD")                                     # X-1 confirmed, in this night only
    n.transfer(5, 2, 1000, cp="X-1")                             # DECLINE MULE_ACTIVITY
    n.transfer(6, 2, 40000, cp="X-2")                            # HOLD 1/1
    n.transfer(7, 2, 40000, cp="X-2")                            # capacity exceeded
    n.end(8)
    return n


def iso_b():
    n = Night("iso_b", "Isolation", [(1, 7000, None), (2, 90000, None)], _iso_rules(), cap=1)
    n.transfer(1, 1, 1000, cp="X-1")
    n.transfer(2, 1, 1000, cp="X-2", memo="hello")               # approved here
    n.bill(3, 1, 100)                                            # not frozen here
    n.login(4, 1, True)
    n.transfer(5, 2, 1000, cp="X-1")                             # X-1 is not a fraudster here
    n.transfer(6, 2, 40000, cp="X-2")                            # this night has its own capacity
    n.transfer(7, 2, 40000, cp="X-2")
    n.end(8)
    return n


# --------------------------------------------------------------------------- Validation
def validation():
    n = Night("validation", "Validation", [(1, 50000, None), (2, 50000, None)], RS("VA-1", []), cap=5)
    n.bill(1, 1, 100)                                            # 2
    probe = n.transfer(2, 1, 1000, cp="X-1", memo="ok")          # 3: every bad copy below uses this seq
    n.transfer(3, 1, 1000, cp="A-2", rail="INTERNAL", bank="Byte City Bank", memo=None, zzz_unknown=1)  # 4
    n.bill(4, 1, 100)                                            # 5
    end = n.end(5)                                               # 6
    base = n.events[probe]
    c = copy.deepcopy(n.cust[1])
    env = {"session_id": n.sid, "seq": probe, "ts": base["ts"], "received_at": base["received_at"]}

    def other(typ, **f):
        d = dict(env, type=typ)
        d.update(f)
        return d

    def mut(path, value=_ABSENT, src=None):
        e = copy.deepcopy(src or base)
        cur = e
        parts = path.split(".")
        for p in parts[:-1]:
            cur = cur[p]
        if value is _ABSENT:
            cur.pop(parts[-1], None)
        else:
            cur[parts[-1]] = value
        return e

    card = other("CARD_TXN", customer=c, account_id="A-1", amount=10, card_id="K-1", entry_mode="POS",
                 merchant={"id": "M-1", "category": "GROCERY", "country": "BD"})
    login = other("LOGIN", customer=c, device_id="D-1", geo="Dhaka", success=True)
    verdict = other("ANALYST_VERDICT", ref_seq=2, verdict="LEGIT")
    cases = []

    def add(label, event, error, soft=False):
        cases.append({"k": "invalid", "label": label, "event": event, "status": 400, "error": error, "soft": soft})

    for label, raw in [("not JSON", b"this is not json"), ("JSON array", b"[1,2,3]"), ("JSON string", b'"hello"'),
                       ("empty body", b""), ("truncated JSON", b'{"session_id": "x", '), ("JSON null", b"null"),
                       ("JSON number", b"42")]:
        cases.append({"k": "raw", "label": label, "body": raw, "status": 400, "error": "MALFORMED_JSON"})

    for p in ("session_id", "seq", "type", "ts", "received_at", "amount", "customer", "customer.id", "account_id",
              "rail", "counterparty", "counterparty.first_seen", "counterparty.account_id", "device_id", "geo"):
        add(f"missing {p}", mut(p), "MISSING_FIELD")
    add("amount null", mut("amount", None), "MISSING_FIELD")
    add("customer.segment null", mut("customer.segment", None), "MISSING_FIELD")
    add("rail null", mut("rail", None), "MISSING_FIELD")
    add("LOGIN missing success", mut("success", src=login), "MISSING_FIELD")
    add("CARD_TXN missing merchant", mut("merchant", src=card), "MISSING_FIELD")
    add("CARD_TXN missing merchant.country", mut("merchant.country", src=card), "MISSING_FIELD")
    add("CARD_TXN missing entry_mode", mut("entry_mode", src=card), "MISSING_FIELD")
    add("BILL_PAY missing biller_category", other("BILL_PAY", customer=c, account_id="A-1", amount=10),
        "MISSING_FIELD")
    add("MFS_CASHOUT missing agent_id", other("MFS_CASHOUT", customer=c, account_id="A-1", amount=10, geo="Dhaka"),
        "MISSING_FIELD")
    add("SALARY_CREDIT missing source", other("SALARY_CREDIT", customer=c, account_id="A-1", amount=10),
        "MISSING_FIELD")
    add("REMITTANCE_IN missing source_country", other("REMITTANCE_IN", customer=c, account_id="A-1", amount=10),
        "MISSING_FIELD")
    add("ANALYST_VERDICT missing ref_seq", mut("ref_seq", src=verdict), "MISSING_FIELD")
    add("ANALYST_VERDICT missing verdict", mut("verdict", src=verdict), "MISSING_FIELD")
    add("DEVICE_CHANGE missing new_device_id", other("DEVICE_CHANGE", customer=c, old_device_id="D-1"),
        "MISSING_FIELD")
    add("PASSWORD_RESET missing method", other("PASSWORD_RESET", customer=c, device_id="D-1"), "MISSING_FIELD")
    add("BENEFICIARY_ADD missing beneficiary", other("BENEFICIARY_ADD", customer=c), "MISSING_FIELD")
    add("BENEFICIARY_ADD missing beneficiary.account_id",
        other("BENEFICIARY_ADD", customer=c, beneficiary={"bank": "B", "name": "N"}), "MISSING_FIELD")
    add("RULES_UPDATE missing rules", other("RULES_UPDATE"), "MISSING_FIELD")
    add("SIM_SWAP missing customer", other("SIM_SWAP"), "MISSING_FIELD")

    for label, v in [("0", 0), ("negative", -100), ("fraction", 10.5), ("string", "100"), ("boolean", True)]:
        add(f"amount {label}", mut("amount", v), "INVALID_FIELD")
    add("unknown rail", mut("rail", "SWIFT"), "INVALID_FIELD")
    add("ts without T or zone", mut("ts", "2026-12-10 22:30:00"), "INVALID_FIELD")
    add("ts not a time", mut("ts", "not-a-time"), "INVALID_FIELD")
    add("ts impossible date", mut("ts", "2026-13-45T22:00:00+06:00"), "INVALID_FIELD")
    add("received_at garbage", mut("received_at", "garbage"), "INVALID_FIELD")
    add("seq as string", mut("seq", str(probe)), "INVALID_FIELD")
    add("seq fraction", mut("seq", probe + 0.5), "INVALID_FIELD")
    add("unknown verdict", mut("verdict", "MAYBE", src=verdict), "INVALID_FIELD")
    add("ref_seq as string", mut("ref_seq", "2", src=verdict), "INVALID_FIELD")
    add("unknown entry_mode", mut("entry_mode", "SWIPE", src=card), "INVALID_FIELD")
    add("unknown segment", mut("customer.segment", "VIP"), "INVALID_FIELD")
    add("unknown age_band", mut("customer.age_band", "99+"), "INVALID_FIELD")
    add("success as string", mut("success", "true", src=login), "INVALID_FIELD")
    add("first_seen wrong format", mut("counterparty.first_seen", "12/10/2026"), "INVALID_FIELD")
    add("memo as number", mut("memo", 12345), "INVALID_FIELD")
    add("customer as string", mut("customer", "C-1"), "INVALID_FIELD")
    add("account_age_days as string", mut("customer.account_age_days", "many"), "INVALID_FIELD")

    add("unknown type", mut("type", "REFUND"), "UNKNOWN_TYPE")
    add("lower-case type", mut("type", "transfer"), "UNKNOWN_TYPE")
    add("unknown session", mut("session_id", "S-never-started"), "UNKNOWN_SESSION")
    add("unknown account", mut("account_id", "A-999"), "UNKNOWN_ACCOUNT")
    internal = mut("rail", "INTERNAL")
    add("INTERNAL to unknown A- account", mut("counterparty.account_id", "A-999", src=internal), "UNKNOWN_ACCOUNT")
    add("INTERNAL to an X- account", internal, "UNKNOWN_ACCOUNT")

    # The PDFs do not settle these; reported but not counted.
    add("received_at earlier than ts", mut("received_at", N_ts_before(base["ts"])), "INVALID_FIELD", soft=True)
    add("account of another customer", mut("account_id", "A-2"), "INVALID_FIELD", soft=True)
    add("seq 0", mut("seq", 0), "INVALID_FIELD", soft=True)
    add("amount 100.0", mut("amount", 100.0), "INVALID_FIELD", soft=True)
    add("type as number", mut("type", 5), "UNKNOWN_TYPE", soft=True)
    add("ts in UTC (Z)", mut("ts", "2026-12-10T16:30:00Z"), "INVALID_FIELD", soft=True)
    add("ref_seq 0", mut("ref_seq", 0, src=verdict), "INVALID_FIELD", soft=True)
    add("NaN amount (not JSON)", None, "MALFORMED_JSON", soft=True)
    cases[-1].update(k="raw", body=json.dumps(base).replace('"amount": 1000', '"amount": NaN').encode())

    n.plan = ([{"k": "seq", "seq": 1}, {"k": "seq", "seq": 2}] + cases +
              [{"k": "seq", "seq": q} for q in range(probe, end + 1)])
    return n


# --------------------------------------------------------------------------- Spec gap: several rules match
def assumption():
    rs = RS("AS-1", [
        R("AS-1", 10, "If the amount is 1000 Taka or more, hold it for the analysts as an account takeover, and "
          "keep checking the rest.", L("event.amount", "gte", 1000), "HOLD", "ACCOUNT_TAKEOVER", False),
        R("AS-2", 20, "If the amount is 50000 Taka or more, decline it as mule activity, freeze the account, and "
          "keep checking the rest.", L("event.amount", "gte", 50000), "DECLINE", "MULE_ACTIVITY", False, freeze=True),
        R("AS-3", 30, "If the amount is 100 Taka or more, approve it with no fraud reason, and keep checking the "
          "rest.", L("event.amount", "gte", 100), "APPROVE", "NONE", False),
        R("AS-4", 40, "If the amount is 2000 Taka or more, hold it for the analysts as an account takeover, and "
          "keep checking the rest.", L("event.amount", "gte", 2000), "HOLD", "ACCOUNT_TAKEOVER", False),
    ])
    n = Night("assumption", "ASSUMPTION A1 (spec silent)", [(1, 1000000, None), (2, 1000000, None)], rs, cap=10,
              note="several rules match at once; the PDFs do not define how they combine")
    n.bill(1, 1, 500)         # AS-3 only
    n.bill(2, 1, 1500)        # AS-1 + AS-3
    n.bill(3, 1, 3000)        # AS-1 + AS-3 + AS-4 (same reason twice)
    n.bill(4, 2, 60000)       # all four: DECLINE + FREEZE
    n.end(5)
    return n


def all_nights():
    from test_night_2 import hard_nights  # second wave: judge-style traps (tests/nw/test_night_2.py)
    return [night0(), ledger(), capacity(), engine(), update(), features(), ooo(), rush(), iso_a(), iso_b(),
            validation(), assumption()] + hard_nights()


def rule_corpus():
    """Every (text -> ground-truth rule) pair used by the nights, for checking the English compiler."""
    seen = {}
    for n in all_nights():
        for rs in n.truth.values():
            for r in rs["rules"]:
                seen.setdefault(r["text"], r)
    return list(seen.values())
