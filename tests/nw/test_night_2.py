"""Test Night 2: hard, judge-style test nights (second wave), one or more per scoring dimension.

Same format as nights.py: every rule carries its spoken English text AND its ground-truth compiled form, and the
expected answers come from the independent oracle (oracle.py). These nights go after the traps the PDFs set on
purpose: booleans that are not numbers, empty lists, NFC, numbers above 2^53, capacity 0, undefined windows,
duplicates of rule updates, out-of-order deliveries across rule updates, several lost events in a row, rushes with
freezes and duplicates inside, and strict validation.

At most one rule matches any event (or the matching rule stops), so nothing here depends on assumption A1.
"""

from __future__ import annotations

import copy

from nights import OUT4, RS, L, Night, R, _never

AMT = "event.amount"


def _eq(v):
    return L(AMT, "eq", v)


# --------------------------------------------------------------------------- Rule engine: type and list traps
def hard_engine():
    rules = [
        R("ANY-EMPTY", 1, "If any one of an empty list of conditions is met, which is never true, decline it as mule "
          "activity, freeze the account, and don't check any further rules.", {"any": []}, "DECLINE",
          "MULE_ACTIVITY", True, freeze=True),
        R("b-low", 5, "If the amount is equal to 1111 Taka, decline it as mule activity, and don't check any further "
          "rules.", _eq(1111), "DECLINE", "MULE_ACTIVITY", True),
        R("B-UP", 5, "If the amount is equal to 1111 Taka, hold it for the analysts as card testing, and don't check "
          "any further rules.", _eq(1111), "HOLD", "CARD_TESTING", True),
        R("N-POS", 0, "Approve it as mule activity when the amount is equal to 2222 Taka, and don't check any further "
          "rules.", _eq(2222), "APPROVE", "MULE_ACTIVITY", True),
        R("N-NEG", -5, "If the amount is equal to 2222 Taka, decline it as card testing and don't check any further "
          "rules.", _eq(2222), "DECLINE", "CARD_TESTING", True),
        R("BOOL-INT", 10, "If whether it was made from the customer's home district is equal to the number 1, "
          "decline it as an account takeover, freeze the account, and don't check any further rules.",
          L("txn.geo_is_home", "eq", 1), "DECLINE", "ACCOUNT_TAKEOVER", True, freeze=True),
        R("BOOL-GT", 11, "If whether it was made from the customer's home district is more than 0, decline it as an "
          "account takeover, freeze the account, and don't check any further rules.",
          L("txn.geo_is_home", "gt", 0), "DECLINE", "ACCOUNT_TAKEOVER", True, freeze=True),
        R("CNT-FALSE", 12, f"If the number of outgoing payments {OUT4} from the same account in the 10 minutes "
          "before this one is equal to false, decline it as mule activity, freeze the account, and don't check any "
          "further rules.", L("f.out_count_10m", "eq", False), "DECLINE", "MULE_ACTIVITY", True, freeze=True),
        R("IN-ZERO", 13, "If whether it was made from the customer's home district is one of these: the number 0, "
          "decline it as an account takeover, freeze the account, and don't check any further rules.",
          L("txn.geo_is_home", "in", [0]), "DECLINE", "ACCOUNT_TAKEOVER", True, freeze=True),
        R("NULL-EQ", 14, "If the memo is equal to null, hold it for the analysts as an account takeover, and don't "
          "check any further rules.", L("event.memo", "eq", None), "HOLD", "ACCOUNT_TAKEOVER", True),
        R("EMPTY-STR", 15, 'If both the amount is equal to 3333 Taka and the memo contains any of these, ignoring '
          'case: "", hold it for the analysts as a social engineering scam, and don\'t check any further rules.',
          {"all": [_eq(3333), L("event.memo", "contains_any", [""])]}, "HOLD", "SOCIAL_ENGINEERING_SCAM", True),
        R("NFC", 16, 'If the memo contains any of these, ignoring case: "CAFÉ", decline it as a social engineering '
          "scam, freeze the account, and don't check any further rules.",
          L("event.memo", "contains_any", ["CAFÉ"]), "DECLINE", "SOCIAL_ENGINEERING_SCAM", True, freeze=True),
        R("NEST5", 17, "Hold it for the analysts as mule activity when both of these are true: first, the amount is "
          "equal to 4444 Taka; second, either the amount is more than 999999999 Taka, or it is not the case that "
          "both the transfer is sent by RTGS and any one of these is true: the customer is an elderly customer. "
          "Don't check any further rules after that.",
          {"all": [_eq(4444), {"any": [
              {"not": {"all": [L("event.rail", "eq", "RTGS"),
                               {"any": [L("event.customer.segment", "eq", "ELDERLY")]}]}},
              L(AMT, "gt", 999999999)]}]}, "HOLD", "MULE_ACTIVITY", True),
        R("TYPE", 18, 'If it\'s a card payment and the merchant\'s country is none of these: "BD", decline it as '
          "card testing, freeze the account, and don't check any further rules.",
          {"all": [L("event.type", "eq", "CARD_TXN"), L("event.merchant.country", "not_in", ["BD"])]}, "DECLINE",
          "CARD_TESTING", True, freeze=True),
        R("CUST", 19, 'If the customer\'s identifier is equal to "C-3" and the amount is equal to 5555 Taka, hold it '
          "for the analysts as a dormant reactivation, and don't check any further rules.",
          {"all": [L("event.customer.id", "eq", "C-3"), _eq(5555)]}, "HOLD", "DORMANT_REACTIVATION", True),
        R("APPR-R", 20, "If the amount is equal to 6666 Taka, approve it as mule activity and don't check any further "
          "rules.", _eq(6666), "APPROVE", "MULE_ACTIVITY", True),
        R("NOT-NEQ", 21, "Hold it for the analysts as an account takeover when both of these are true: the amount is "
          'equal to 7171 Taka, and it is not the case that the payee\'s bank is not equal to "Byte City Bank". '
          "Don't check any further rules after that.",
          {"all": [_eq(7171), {"not": L("event.counterparty.bank", "neq", "Byte City Bank")}]}, "HOLD",
          "ACCOUNT_TAKEOVER", True),
        R("AMT-NOTIN", 22, "If all of these are true: the amount is 8181 Taka or more, the amount is 8181 Taka or "
          'less, and the amount is none of these: the string "8181", decline it as card testing, and don\'t check '
          "any further rules.",
          {"all": [L(AMT, "gte", 8181), L(AMT, "lte", 8181), L(AMT, "not_in", ["8181"])]}, "DECLINE",
          "CARD_TESTING", True),
        R("UNDEF-NOT", 23, "Hold it for the analysts as an account takeover when both of these are true: the amount "
          "is equal to 9191 Taka, and it is not the case that the customer has failed to log in 1 or more times in "
          "the 50 minutes before this event. Don't check any further rules after that.",
          {"all": [_eq(9191), {"not": L("f.failed_logins_50m", "gte", 1)}]}, "HOLD", "ACCOUNT_TAKEOVER", True),
        R("UNDEF-WIN", 24, "If the amount is equal to 9292 Taka and the customer has failed to log in 1 or more "
          "times in the 50 minutes before this event, decline it as an account takeover, freeze the account, and "
          "don't check any further rules.",
          {"all": [_eq(9292), L("f.failed_logins_50m", "gte", 1)]}, "DECLINE", "ACCOUNT_TAKEOVER", True,
          freeze=True),
        R("DIS-F", 25, f"If the total amount of the outgoing payments {OUT4} from the same account in the 60 minutes "
          "before this one, not counting this one, is 1 Taka or more, decline it as mule activity, freeze the "
          "account, and don't check any further rules.", L("f.out_sum_60m", "gte", 1), "DECLINE", "MULE_ACTIVITY",
          True, freeze=True, enabled=False),
        R("BIG", 3000000000, "If the amount is 9007199254740993 Taka or more, decline it as mule activity and don't "
          "check any further rules.", L(AMT, "gte", 9007199254740993), "DECLINE", "MULE_ACTIVITY", True),
        R("CATCH", 4000000000, "If all of an empty list of conditions are met, which is always true, approve it with "
          "no fraud reason, and keep checking the rest.", {"all": []}, "APPROVE", "NONE", False),
    ]
    n = Night("hard_engine", "Rule engine", [
        (1, 10 ** 17, None),
        (2, 1000000, {"segment": "ELDERLY", "age_band": "60+", "home_geo": "Sylhet"}),
        (3, 1000000, {"segment": "STUDENT", "age_band": "18-25"}),
    ], RS("HE-1", rules), cap=50, note="bool vs number, empty lists, NFC, >2^53, undefined window, id codepoints")
    n.login(1, 1, False)
    n.bill(2, 1, 1111)                        # "B-UP" < "b-low" in codepoints -> HOLD CARD_TESTING
    n.bill(3, 1, 2222)                        # priority -5 before 0 -> DECLINE CARD_TESTING, no freeze
    n.transfer(4, 1, 9007199254740992)        # one below the 2^53+1 threshold -> CATCH
    n.transfer(5, 1, 9007199254740993)        # BIG -> DECLINE
    n.transfer(6, 1, 500, geo="Chattogram")   # false is not 0, not in [0] -> CATCH
    n.transfer(7, 1, 500)                     # true is not the number 1, not > 0 -> CATCH
    n.bill(8, 3, 100)                         # out_count 0 is not false -> CATCH
    n.transfer(9, 1, 3333, memo="")           # "" contains "" -> HOLD
    n.transfer(10, 1, 3333)                   # memo absent -> CATCH
    n.transfer(11, 1, 3333, memo=None)        # memo null: eq null never true -> CATCH
    n.transfer(12, 2, 4444)                   # NEST5 -> HOLD
    n.transfer(13, 2, 4444, rail="RTGS")      # elderly by RTGS -> CATCH
    n.bill(14, 3, 5555)                       # CUST -> HOLD DORMANT_REACTIVATION
    n.bill(15, 1, 6666)                       # APPROVE with a fraud reason
    n.bill(16, 1, 7171)                       # bank missing: neq false, not -> true -> HOLD
    n.transfer(17, 1, 7171)                   # "Other Bank" -> CATCH
    n.transfer(18, 1, 7171, cp="A-2", rail="INTERNAL", bank="Byte City Bank")   # HOLD; A-2 not credited
    n.bill(19, 2, 8181)                       # number is none of ["8181"] -> DECLINE
    n.bill(20, 1, 9191)                       # 50-minute window undefined -> not(missing) -> HOLD
    n.bill(21, 1, 9292)                       # undefined -> CATCH
    n.transfer(22, 3, 1000, memo="Café bill")   # NFD memo, NFC rule -> DECLINE + FREEZE A-3
    n.bill(23, 3, 10)                         # ACCOUNT_FROZEN
    n.card(24, 2, 300, country="BD")          # CATCH
    n.card(25, 1, 300, country="IN")          # TYPE -> DECLINE + FREEZE A-1
    n.end(26)
    return n


# --------------------------------------------------------------------------- Rule engine: capacity 0, defaults
def hard_cap0():
    rs = RS("HC-1", [R("HC-1", 10, "Hold it for the analysts as mule activity when the amount is at least 1000 Taka, "
                       "and keep checking the rest.", L(AMT, "gte", 1000), "HOLD", "MULE_ACTIVITY", False)])
    n = Night("hard_cap0", "Rule engine", [(1, 100000, None)], rs, cap=0, note="hold capacity 0; non-NONE defaults")
    n.transfer(1, 1, 5000)                    # HOLD -> capacity 0 -> APPROVE HOLD_CAPACITY_EXCEEDED, [HC-1]
    n.bill(2, 1, 100)                         # default APPROVE
    n.update(3, RS("HC-2", [], default=("HOLD", "DORMANT_REACTIVATION")))
    n.bill(4, 1, 100)                         # default HOLD -> exceeded, matched []
    n.update(5, RS("HC-3", [], default=("DECLINE", "MULE_ACTIVITY")))
    n.bill(6, 1, 100)                         # default DECLINE with its reason, no freeze
    n.bill(7, 1, 100)                         # still not frozen
    n.end(8)
    return n


def hard_midnight():
    n = Night("hard_midnight", "Rule engine", [(1, 100000, None)], RS("HM-1", [], default=("HOLD", "NONE")), cap=1,
              note="default HOLD uses capacity; hour boundary across midnight")
    h = n.bill(118, 1, 100)                   # 23:58 HOLD 1/1
    n.bill(119, 1, 100, s=59)                 # 23:59:59 exceeded
    n.bill(120, 1, 100)                       # 00:00:00 next day -> new hour -> HOLD
    n.verdict(121, h, "LEGIT")                # capacity never comes back
    n.bill(122, 1, 100)                       # exceeded
    n.end(123)
    return n


# --------------------------------------------------------------------------- Ledger
def hard_ledger():
    rs = RS("HL-1", [
        R("HL-CF", 1, "If the bank's analysts have confirmed this payee as a fraudster, decline it as mule activity "
          "and don't check any further rules.", L("counterparty.confirmed_fraud", "eq", True), "DECLINE",
          "MULE_ACTIVITY", True),
        R("HL-FRZ", 5, 'Decline it as a social engineering scam and freeze the account when the memo contains any of '
          'these, ignoring case: "freeze me". Once that matches, don\'t check any further rules.',
          L("event.memo", "contains_any", ["freeze me"]), "DECLINE", "SOCIAL_ENGINEERING_SCAM", True, freeze=True),
        R("HL-HOLD", 10, "If the amount is 40000 Taka or more, hold it for the analysts as mule activity, and keep "
          "checking the rest.", L(AMT, "gte", 40000), "HOLD", "MULE_ACTIVITY", False),
    ])
    n = Night("hard_ledger", "Ledger", [(1, 100000, None), (2, 50000, None), (3, 0, None), (4, 200000, None)], rs,
              cap=2)
    bcb = {"rail": "INTERNAL", "bank": "Byte City Bank"}
    h1 = n.transfer(1, 1, 45000, cp="A-3", **bcb)          # HOLD 1/2: A-1 55000, A-3 still 0
    n.transfer(2, 2, 10, memo="Please FREEZE ME now")      # DECLINE + FREEZE A-2 (50000)
    n.transfer(3, 1, 1000, cp="A-2", **bcb)                # A-1 54000, credit into frozen A-2 -> 51000
    n.verdict(4, h1, "LEGIT")                              # captured: A-3 45000
    h5 = n.bill(5, 3, 45000)                               # HOLD 2/2: A-3 0
    n.bill(6, 3, 1)                                        # INSUFFICIENT_FUNDS
    n.verdict(7, h5, "FRAUD")                              # released: A-3 45000
    t8 = n.transfer(8, 1, 50000, cp="X-9")                 # capacity used -> APPROVE HCE: A-1 4000
    n.verdict(9, t8, "LEGIT")                              # not a HOLD -> nothing
    n.verdict(10, t8, "FRAUD")                             # no money; X-9 confirmed fraudster
    n.transfer(11, 3, 100, cp="X-9")                       # HL-CF -> DECLINE
    t12 = n.transfer(12, 1, 5000, cp="X-77")               # INSUFFICIENT_FUNDS
    n.verdict(13, t12, "FRAUD")                            # X-77 confirmed whatever we decided
    n.transfer(14, 3, 100, cp="X-77")                      # DECLINE
    c15 = n.cashout(15, 3, 100)                            # APPROVE: A-3 44900
    n.verdict(16, c15, "FRAUD")                            # not a hold, not a transfer -> nothing
    n.salary(17, 2, 1000)                                  # frozen still credited: 52000
    n.bill(18, 2, 10)                                      # ACCOUNT_FROZEN at 52000
    h19 = n.transfer(61, 3, 44000, cp="A-1", **bcb)        # 23:01 new hour -> HOLD 1/2: A-3 900
    n.verdict(62, h19, "FRAUD")                            # A-3 44900; A-1 gets nothing
    n.bill(63, 1, 4000)                                    # exactly the balance -> 0
    n.remit(64, 1, 10)                                     # 10
    h4 = n.transfer(65, 4, 45000, cp="X-5")                # HOLD 2/2: A-4 155000
    n.transfer(66, 4, 10, memo="freeze me")                # DECLINE + FREEZE A-4
    n.verdict(67, h4, "FRAUD")                             # released into a frozen account: 200000
    n.salary(68, 4, 1)                                     # 200001
    n.verdict(69, h4, "LEGIT")                             # already resolved -> nothing
    n.salary(70, 4, 1)                                     # 200002
    n.transfer(71, 1, 10, cp="X-9")                        # confirmed payee -> DECLINE (balance 10)
    lost = n.transfer(72, 3, 5, cp="X-99")                 # lost on the network
    n.verdict(73, lost, "FRAUD")                           # never processed -> nothing, X-99 not confirmed
    n.transfer(74, 3, 10, cp="X-99")                       # APPROVE
    end = n.end(75)
    n.plan = [{"k": "seq", "seq": q} if q != lost else {"k": "drop", "seq": q} for q in range(1, end)] + [
        {"k": "late", "seq": lost}, {"k": "seq", "seq": end}]
    return n


# --------------------------------------------------------------------------- Idempotency
def hard_idem():
    v1 = RS("HI-1", [R("HI-1", 10, "If the amount is 10000 Taka or more, hold it for the analysts as an account "
                       "takeover, and keep checking the rest.", L(AMT, "gte", 10000), "HOLD", "ACCOUNT_TAKEOVER",
                       False)])
    v2 = RS("HI-2", [R("HI-2", 10, "If the amount is 1 Taka or more, decline it as mule activity, and don't check "
                       "any further rules.", L(AMT, "gte", 1), "DECLINE", "MULE_ACTIVITY", True)])
    n = Night("hard_idem", "Idempotency", [(1, 100000, None)], v1, cap=5)
    h = n.transfer(1, 1, 20000)          # 2  HOLD: 80000
    vd = n.verdict(2, h, "FRAUD")        # 3  released: 100000
    u2 = n.update(3, v2)                 # 4
    n.bill(4, 1, 100)                    # 5  DECLINE
    n.update(5, RS("HI-3", []))          # 6  no rules
    n.bill(6, 1, 100)                    # 7  APPROVE 99900 (v3, not v2 again)
    b8 = n.bill(7, 1, 100)               # 8  APPROVE 99800
    lost = n.bill(8, 1, 100)             # 9  lost
    b10 = n.bill(9, 1, 100)              # 10 APPROVE 99700
    b11 = n.bill(10, 1, 100)             # 11
    b12 = n.bill(11, 1, 100)             # 12
    end = n.end(12)                      # 13
    cfg2 = copy.deepcopy(n.events[1]["config"])
    cfg2["hold_capacity_per_hour"] = 99
    bad8 = copy.deepcopy(n.events[b8])
    bad8["amount"] = 0
    bad8["session_id"] = n.sid
    n.plan = [
        {"k": "seq", "seq": 1}, {"k": "seq", "seq": h}, {"k": "seq", "seq": vd},
        {"k": "dup", "seq": vd},                                   # re-delivered verdict: no second release
        {"k": "dup_raw", "seq": h},                                # same payload, other key order and spacing
        {"k": "seq", "seq": u2}, {"k": "seq", "seq": 5}, {"k": "seq", "seq": 6},
        {"k": "dup", "seq": u2},                                   # old RULES_UPDATE again: HI-3 stays live
        {"k": "seq", "seq": 7},
        {"k": "mismatch", "seq": vd, "patch": {"verdict": "LEGIT"}},
        {"k": "dup", "seq": vd},
        {"k": "mismatch", "seq": 1, "patch": {"config": cfg2}},    # SESSION_START with another config
        {"k": "dup", "seq": 1},
        {"k": "invalid", "label": "invalid copy of the next seq (amount 0)", "event": bad8, "status": 400,
         "error": "INVALID_FIELD"},
        {"k": "invalid", "label": "same invalid copy again", "event": bad8, "status": 400, "error": "INVALID_FIELD"},
        {"k": "seq", "seq": b8},
        {"k": "dup", "seq": b8, "patch": {"received_at": "2026-12-10T22:09:59+06:00"}, "soft": True,
         "label": "duplicate with another received_at"},
        {"k": "drop", "seq": lost}, {"k": "seq", "seq": b10},
        {"k": "late", "seq": lost}, {"k": "late", "seq": lost},
        {"k": "wave", "items": [{"q": b12}, {"mismatch": b12, "patch": {"amount": 5}}, {"q": b11}]},
        {"k": "dup", "seq": b12}, {"k": "seq", "seq": end}, {"k": "dup", "seq": end},
    ]
    return n


# --------------------------------------------------------------------------- Out of order
def hard_ooo():
    v1 = RS("HO-1", [R("HO-1", 10, "If the amount is 5000 Taka or more, hold it for the analysts as an account "
                       "takeover, and keep checking the rest.", L(AMT, "gte", 5000), "HOLD", "ACCOUNT_TAKEOVER",
                       False)])
    v2 = RS("HO-2", [R("HO-2", 10, "If the amount is 1 Taka or more, decline it as mule activity, and don't check "
                       "any further rules.", L(AMT, "gte", 1), "DECLINE", "MULE_ACTIVITY", True)])
    v3 = RS("HO-3", [R("HO-3", 10, "Hold it for the analysts as card testing when the amount is 5000 Taka or more, "
                       "and keep checking the rest.", L(AMT, "gte", 5000), "HOLD", "CARD_TESTING", False)])
    v4 = RS("HO-4", [R("HO-4", 10, "If the amount is 1 Taka or more, decline it as an account takeover, freeze the "
                       "account, and don't check any further rules.", L(AMT, "gte", 1), "DECLINE",
                       "ACCOUNT_TAKEOVER", True, freeze=True)])
    n = Night("hard_ooo", "Out-of-order handling", [(1, 1000000, None)], v1, cap=20)
    n.bill(1, 1, 100)                                   # 2
    n.update(2, v2)                                     # 3
    n.bill(3, 1, 100)                                   # 4 arrives before 3: must use HO-2 -> DECLINE
    n.bill(4, 1, 100)                                   # 5 arrives after 6 but is older: HO-2 -> DECLINE
    n.update(5, v3)                                     # 6
    h = n.transfer(6, 1, 6000)                          # 7 HOLD CARD_TESTING
    v = n.verdict(7, h, "FRAUD")                        # 8 arrives before its hold
    n.bill(8, 1, 100)                                   # 9 balance shows the release
    drops = [n.bill(9 + i, 1, 100) for i in range(5)]   # 10..14 lost, five in a row
    after = n.bill(15, 1, 100)                          # 15
    sal = n.salary(16, 1, 1000)                         # 16
    upd4 = n.update(17, v4)                             # 17 lost RULES_UPDATE
    b18 = n.bill(18, 1, 100)                            # 18 still HO-3 -> APPROVE
    t19 = n.transfer(19, 1, 6000)                       # 19 HO-3 HOLD, not HO-4
    a = n.bill(20, 1, 100)                              # 20
    b = n.bill(21, 1, 100)                              # 21
    rev = [n.bill(22 + i, 1, 100) for i in range(6)]    # 22..27
    lost = n.cashout(28, 1, 500)                        # 28 lost
    rush = [n.bill(29, 1, 100, s=i) for i in range(10)]  # 29..38 all at once behind the gap
    end = n.end(30)
    bad = copy.deepcopy(n.events[a])
    bad["amount"] = -1
    n.plan = (
        [{"k": "seq", "seq": 1}, {"k": "seq", "seq": 2}, {"k": "ooo", "order": [4, 3]}, {"k": "ooo", "order": [6, 5]},
         {"k": "ooo", "order": [v, h]}, {"k": "seq", "seq": 9}]
        + [{"k": "drop", "seq": q} for q in drops] + [{"k": "seq", "seq": after}]
        + [{"k": "late", "seq": q} for q in drops]
        + [{"k": "seq", "seq": sal}, {"k": "drop", "seq": upd4}, {"k": "seq", "seq": b18},
           {"k": "late", "seq": upd4}, {"k": "seq", "seq": t19},
           {"k": "wave", "items": [{"bad": bad, "status": 400, "error": "INVALID_FIELD",
                                    "label": "invalid copy of a missing seq does not fill the gap"},
                                   {"q": b}, {"q": a}]},
           {"k": "ooo", "order": list(reversed(rev))},
           {"k": "drop", "seq": lost}, {"k": "rush", "seqs": rush}, {"k": "late", "seq": lost},
           {"k": "seq", "seq": end}]
    )
    return n


# --------------------------------------------------------------------------- Concurrency
def hard_rush():
    rs = RS("HR-1", [
        R("HR-F", 5, 'If the memo contains any of these, ignoring case: "mule", decline it as mule activity, freeze '
          "the account, and don't check any further rules.", L("event.memo", "contains_any", ["mule"]), "DECLINE",
          "MULE_ACTIVITY", True, freeze=True),
        R("HR-H", 10, "If the amount is 50000 Taka or more, hold it for the analysts as an account takeover, and "
          "keep checking the rest.", L(AMT, "gte", 50000), "HOLD", "ACCOUNT_TAKEOVER", False),
    ])
    rs2 = RS("HR-2", [R("HR-2", 10, "If the amount is 1 Taka or more, decline it as card testing, and don't check "
                        "any further rules.", L(AMT, "gte", 1), "DECLINE", "CARD_TESTING", True)])
    n = Night("hard_rush", "Concurrency", [(1, 100000, None), (2, 100000, None), (3, 0, None), (4, 300000, None)],
              rs, cap=3)
    a = [n.transfer(1, 1, 1000, s=i, memo=("send to MULE" if i == 9 else "ok")) for i in range(20)]
    bcb = {"rail": "INTERNAL", "bank": "Byte City Bank"}
    b = []
    for i in range(15):                                  # ping-pong A-2 <-> A-3; A-3 starts at 0
        b.append(n.transfer(2, 2, 5000, cp="A-3", s=2 * i, **bcb))
        b.append(n.transfer(2, 3, 5000, cp="A-2", s=2 * i + 1, **bcb))
    c0 = n.transfer(3, 4, 50000, s=0)                    # HOLD 1/3
    c1 = n.transfer(3, 4, 50000, s=1)                    # HOLD 2/3
    c2 = n.transfer(3, 4, 50000, s=2)                    # HOLD 3/3
    cv = n.verdict(3, c0, "FRAUD", s=3)                  # release inside the rush
    c3 = n.transfer(3, 4, 50000, s=4)                    # HCE
    c4 = n.transfer(3, 4, 50000, s=5)                    # HCE
    c5 = n.cashout(3, 4, 60000, s=6)                     # HCE
    c6 = n.bill(3, 4, 50000, s=7)                        # INSUFFICIENT? (depends on exact order)
    c = [c0, c1, c2, cv, c3, c4, c5, c6]
    d = [n.bill(4, 2, 10, s=i) for i in range(10)]
    d.append(n.update(4, rs2, s=10))
    d += [n.bill(4, 2, 10, s=11 + i) for i in range(10)]
    end = n.end(5)
    n.plan = [{"k": "seq", "seq": 1}, {"k": "rush", "seqs": a + [a[3], a[9], a[15]]},
              {"k": "rush", "seqs": b + [b[0], b[7]]}, {"k": "rush", "seqs": c + [cv]},
              {"k": "rush", "seqs": d}, {"k": "seq", "seq": end}]
    return n


# --------------------------------------------------------------------------- Isolation
def _hiso_rules():
    return RS("HS-1", [
        R("HS-2", 5, "If the bank's analysts have confirmed this payee as a fraudster, decline it as mule activity, "
          "freeze the account, and don't check any further rules.", L("counterparty.confirmed_fraud", "eq", True),
          "DECLINE", "MULE_ACTIVITY", True, freeze=True),
        R("HS-1", 10, "If the amount is 20000 Taka or more, hold it for the analysts as an account takeover, and "
          "keep checking the rest.", L(AMT, "gte", 20000), "HOLD", "ACCOUNT_TAKEOVER", False),
    ])


def hard_iso_c():
    n = Night("hard_iso_c", "Isolation", [(1, 50000, None), (2, 50000, None)], _hiso_rules(), cap=1)
    t = n.transfer(1, 1, 25000, cp="X-7")                # HOLD 1/1
    n.verdict(2, t, "FRAUD")                             # released, X-7 confirmed here only
    n.transfer(3, 2, 100, cp="X-7")                      # DECLINE + FREEZE A-2
    n.update(4, RS("HS-9", [], default=("DECLINE", "MULE_ACTIVITY")))
    n.transfer(5, 1, 100, cp="X-8")                      # default DECLINE here only
    n.bill(6, 2, 10)                                     # ACCOUNT_FROZEN here only
    n.end(7)
    return n


def hard_iso_d():
    n = Night("hard_iso_d", "Isolation", [(1, 90000, None), (2, 10, None)], _hiso_rules(), cap=1)
    n.transfer(1, 1, 25000, cp="X-8")                    # HOLD: own capacity
    n.transfer(2, 1, 100, cp="X-7")                      # X-7 is not a fraudster here
    n.transfer(3, 2, 10, cp="X-7")                       # APPROVE, A-2 not frozen here
    n.transfer(4, 1, 30000, cp="X-9")                    # capacity used -> HCE
    n.transfer(5, 1, 100, cp="X-8")                      # HS-1 rules still live here -> APPROVE
    n.bill(6, 2, 1)                                      # INSUFFICIENT_FUNDS (balance 0)
    n.end(7)
    return n


# --------------------------------------------------------------------------- Facts & features
def hard_facts():
    leaves = [
        (f"the account has already sent 500 or more outgoing payments {OUT4} in the 10 minutes before this one",
         L("f.out_count_10m", "gte", 500)),
        (f"the total amount of the outgoing payments {OUT4} from the same account in the 30 minutes before this "
         "one, not counting this one, is 900000000 Taka or more", L("f.out_sum_30m", "gte", 900000000)),
        (f"the latest earlier outgoing payment {OUT4} from the same account was 0 minutes ago or less",
         L("f.mins_since_out", "lte", 0)),
        ("what the customer could still spend from the account just before this event is less than 1 Taka",
         L("account.balance", "lt", 1)),
        ("the amount as a percentage of the customer's average monthly outgoing amount is 900000000 or more",
         L("txn.amount_pct_of_monthly_avg", "gte", 900000000)),
        ("the customer last added this payee as a beneficiary 0 minutes ago or less",
         L("counterparty.mins_since_beneficiary_add", "lte", 0)),
        ("the bank's analysts have confirmed this payee as a fraudster", L("counterparty.confirmed_fraud", "eq", True)),
        ("it's a transfer to a payee this customer has never paid before", L("counterparty.is_new", "eq", True)),
        ("the total amount of the customer's transfers or logins in the 60 minutes before this event is 900000000 "
         "Taka or more", L("f.cust_amt_60m", "gte", 900000000)),
        ("the number of different customers among the logins or transfers on the same device in the 60 minutes "
         "before this event is 5 or more", L("f.dev_people_60m", "gte", 5)),
        ("the number of different MFS agents among the MFS cash-outs from the same account in the 90 minutes "
         "before this one, counting this one, is 5 or more", L("f.agents_90m", "gte", 5)),
        ('the method of the customer\'s latest password reset is one of these: "CALL_CENTER"',
         L("f.last_reset_method", "in", ["CALL_CENTER"])),
        ("the customer made 5 or more MFS cash-outs in the 60 minutes before this one", L("f.cash_count_60m", "gte", 5)),
        ("the number of different sending accounts among the transfers to the same payee account in the 15 minutes "
         "before this one, counting this one, is 5 or more", L("f.senders_15m", "gte", 5)),
        ("the number of different sending accounts among the earlier transfers to the same payee account in the 60 "
         "minutes before this one, not counting this one, is 5 or more", L("f.payers_60m", "gte", 5)),
    ]
    rules = [
        R("HF-STOP", 1, "If the amount is equal to 4321 Taka, approve it with no fraud reason, and don't check any "
          "further rules.", _eq(4321), "APPROVE", "NONE", True),
        R("HF-FRZ", 2, 'If the memo contains any of these, ignoring case: "freeze", decline it as mule activity, '
          "freeze the account, and don't check any further rules.", L("event.memo", "contains_any", ["freeze"]),
          "DECLINE", "MULE_ACTIVITY", True, freeze=True),
        _never("HF-NEVER", 10, leaves),
    ]
    n = Night("hard_facts", "Facts & features", [
        (1, 10000, None),
        (2, 50000, {"avg_monthly_out": 100}),
        (3, 50000, None),
    ], RS("HF-1", rules), cap=5, note="history keeps declined events, drops invalid ones; facts echoed past a stop")
    n.bill(1, 1, 999999)                                  # INSUFFICIENT_FUNDS, but it is in the history
    n.bill(2, 1, 100)                                     # out_count 1, mins_since_out 1
    n.transfer(3, 1, 4321)                                # HF-STOP: later rules' facts are still echoed
    n.transfer(4, 1, 100, memo="please freeze")           # DECLINE + FREEZE A-1
    n.bill(5, 1, 100)                                     # ACCOUNT_FROZEN (still history)
    t6 = n.transfer(6, 2, 299, cp="X-1")                  # pct 299; an invalid copy came first
    n.transfer(7, 2, 1, cp="X-1")                         # pct 1
    t8 = n.transfer(8, 3, 1, cp="X-1")                    # pct 0; senders_15m 2, payers_60m 1
    n.benadd(9, 2, "X-2")
    n.benadd(10, 3, "X-2")                                # another customer's add does not count for C-2
    n.transfer(12, 2, 10, cp="X-2", s=30)                 # 3 full minutes since C-2's add
    n.benadd(13, 2, "X-2")
    n.transfer(13, 2, 10, cp="X-2", s=59)                 # 0 minutes (59 s)
    n.bill(14, 2, 10)                                     # 1 s after the last out -> 0
    n.bill(15, 2, 10, s=58)                               # 1 min 58 s -> 1
    n.verdict(16, t8, "FRAUD")                            # X-1 confirmed
    n.transfer(17, 2, 10, cp="X-1", first_seen="2026-12-01")
    ti = n.transfer(18, 2, 10, cp="A-3", rail="INTERNAL", bank="Byte City Bank")
    n.verdict(19, ti, "FRAUD")                            # internal payee A-3 confirmed
    n.transfer(20, 2, 10, cp="A-3", rail="INTERNAL", bank="Byte City Bank")
    n.login(21, 3, True, device="D-2")                    # C-3 on C-2's device
    n.transfer(22, 2, 10, cp="X-5", device="D-2")         # dev_people_60m 2
    n.reset(23, 2, "")                                    # empty method is present
    n.bill(24, 2, 10)                                     # last_reset_method ""
    n.cashout(25, 2, 10, agent="AG-1")
    n.cashout(26, 2, 10, agent="AG-1")
    n.transfer(27, 2, 10, cp="X-5")                       # agents_90m 1 (transfer does not count itself)
    n.cashout(28, 2, 10, agent="AG-2")                    # agents_90m 2
    end = n.end(30)
    bad = copy.deepcopy(n.events[t6])
    bad["amount"] = 0
    plan = [{"k": "seq", "seq": q} for q in range(1, end + 1)]
    i = t6 - 1
    plan[i:i] = [{"k": "invalid", "label": "invalid copy (amount 0) must not enter the history", "event": bad,
                  "status": 400, "error": "INVALID_FIELD"}]
    n.plan = plan
    return n


# --------------------------------------------------------------------------- Validation
def hard_validation():
    n = Night("hard_validation", "Validation", [(1, 50000, None), (2, 50000, None)], RS("HV-1", []), cap=5)
    n.bill(1, 1, 100)                                            # 2
    probe = n.transfer(2, 1, 1000, cp="X-1", memo="ok")          # 3: bad copies below use this seq
    odd = n.transfer(3, 1, 10, cp="X-1", memo="টাকা পাঠাও 🙏 ok") # 4: valid, Bangla + emoji
    n.events[odd]["customer"]["vip_note"] = {"nested": [1, 2]}   # unlisted nested field: ignore
    n.events[odd]["counterparty"]["iban"] = None
    n.card(4, 1, 10)                                             # 5
    end = n.end(5)                                               # 6
    base = n.events[probe]
    c = copy.deepcopy(n.cust[1])
    env = {"session_id": n.sid, "seq": probe, "ts": base["ts"], "received_at": base["received_at"]}

    def other(typ, **f):
        d = dict(env, type=typ)
        d.update(f)
        return d

    def mut(path, value=None, src=None, drop=False):
        e = copy.deepcopy(src or base)
        cur = e
        parts = path.split(".")
        for p in parts[:-1]:
            cur = cur[p]
        if drop:
            cur.pop(parts[-1], None)
        else:
            cur[parts[-1]] = value
        return e

    card = other("CARD_TXN", customer=c, account_id="A-1", amount=10, card_id="K-1", entry_mode="POS",
                 merchant={"id": "M-1", "category": "GROCERY", "country": "BD"})
    login = other("LOGIN", customer=c, device_id="D-1", geo="Dhaka", success=True)
    verdict = other("ANALYST_VERDICT", ref_seq=2, verdict="LEGIT")
    sal = other("SALARY_CREDIT", customer=c, account_id="A-1", amount=10, source="X Ltd")
    cases = []

    def add(label, event, error, soft=False):
        cases.append({"k": "invalid", "label": label, "event": event, "status": 400, "error": error, "soft": soft})

    for label, raw in [("empty object", b"{}"), ("trailing garbage", b'{"a": 1} trailing'),
                       ("JSON true", b"true"), ("single-quoted keys", b"{'seq': 1}")]:
        err = "MISSING_FIELD" if label == "empty object" else "MALFORMED_JSON"
        cases.append({"k": "raw", "label": label, "body": raw, "status": 400, "error": err})

    add("seq true (a boolean is not an integer)", mut("seq", True), "INVALID_FIELD")
    add("seq negative", mut("seq", -3), "INVALID_FIELD")
    add("seq null", mut("seq", None), "MISSING_FIELD")
    add("type null", mut("type", None), "MISSING_FIELD")
    add("customer null", mut("customer", None), "MISSING_FIELD")
    add("counterparty null", mut("counterparty", None), "MISSING_FIELD")
    add("counterparty as a list", mut("counterparty", ["X-1"]), "INVALID_FIELD")
    add("counterparty.name missing", mut("counterparty.name", drop=True), "MISSING_FIELD")
    add("counterparty.bank null", mut("counterparty.bank", None), "MISSING_FIELD")
    add("customer.home_geo missing", mut("customer.home_geo", drop=True), "MISSING_FIELD")
    add("customer.avg_monthly_out null", mut("customer.avg_monthly_out", None), "MISSING_FIELD")
    add("customer.last_active_days missing", mut("customer.last_active_days", drop=True), "MISSING_FIELD")
    add("customer.age_band '60' (not an enum value)", mut("customer.age_band", "60"), "INVALID_FIELD")
    add("customer.segment lower-case", mut("customer.segment", "salaried"), "INVALID_FIELD")
    add("first_seen impossible date", mut("counterparty.first_seen", "2026-02-30"), "INVALID_FIELD")
    add("first_seen with a time", mut("counterparty.first_seen", "2026-12-01T00:00:00+06:00"), "INVALID_FIELD")
    add("ts with fractional seconds", mut("ts", base["ts"].replace("+06:00", ".5+06:00")), "INVALID_FIELD")
    add("ts without seconds", mut("ts", base["ts"][:16] + "+06:00"), "INVALID_FIELD")
    add("rail lower-case", mut("rail", "npsb"), "INVALID_FIELD")
    add("device_id as a number", mut("device_id", 7), "INVALID_FIELD")
    add("geo as a number", mut("geo", 7), "INVALID_FIELD")
    add("account_id as a number", mut("account_id", 1), "INVALID_FIELD")
    add("amount as a numeric string with spaces", mut("amount", " 1000"), "INVALID_FIELD")
    add("LOGIN success 1", mut("success", 1, src=login), "INVALID_FIELD")
    add("LOGIN success null", mut("success", None, src=login), "MISSING_FIELD")
    add("LOGIN geo missing", mut("geo", src=login, drop=True), "MISSING_FIELD")
    add("CARD entry_mode lower-case", mut("entry_mode", "pos", src=card), "INVALID_FIELD")
    add("CARD merchant as a string", mut("merchant", "M-1", src=card), "INVALID_FIELD")
    add("CARD card_id missing", mut("card_id", src=card, drop=True), "MISSING_FIELD")
    add("CARD merchant.id null", mut("merchant.id", None, src=card), "MISSING_FIELD")
    add("verdict lower-case", mut("verdict", "fraud", src=verdict), "INVALID_FIELD")
    add("ref_seq true", mut("ref_seq", True, src=verdict), "INVALID_FIELD")
    add("ref_seq 2.5", mut("ref_seq", 2.5, src=verdict), "INVALID_FIELD")
    add("SALARY_CREDIT to an unknown account", mut("account_id", "A-77", src=sal), "UNKNOWN_ACCOUNT")
    add("LOGIN in an unknown session", mut("session_id", n.sid + "-ghost", src=login), "UNKNOWN_SESSION")
    add("type with a trailing space", mut("type", "TRANSFER "), "UNKNOWN_TYPE")
    new = {"session_id": n.sid + "-new", "seq": 1, "type": "SESSION_START", "ts": base["ts"],
           "received_at": base["received_at"]}
    add("SESSION_START without config", dict(new), "MISSING_FIELD")
    cfg = copy.deepcopy(n.events[1]["config"])
    cfg.pop("accounts")
    add("SESSION_START config without accounts", dict(new, config=cfg), "MISSING_FIELD", soft=True)
    cfg = copy.deepcopy(n.events[1]["config"])
    cfg["hold_capacity_per_hour"] = "5"
    add("SESSION_START hold capacity as a string", dict(new, config=cfg), "INVALID_FIELD", soft=True)
    add("session_id as a number", mut("session_id", 14), "INVALID_FIELD", soft=True)
    add("customer.avg_monthly_out negative", mut("customer.avg_monthly_out", -1), "INVALID_FIELD", soft=True)
    add("ts with another zone (+05:00)", mut("ts", base["ts"].replace("+06:00", "+05:00")), "INVALID_FIELD",
        soft=True)

    n.plan = ([{"k": "seq", "seq": 1}, {"k": "seq", "seq": 2}] + cases +
              [{"k": "seq", "seq": q} for q in range(probe, end + 1)])
    return n


def hard_nights():
    return [hard_engine(), hard_cap0(), hard_midnight(), hard_ledger(), hard_idem(), hard_ooo(), hard_rush(),
            hard_iso_c(), hard_iso_d(), hard_facts(), hard_validation()]
