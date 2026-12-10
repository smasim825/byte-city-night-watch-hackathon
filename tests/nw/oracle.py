"""Independent reference engine for Night Watch.

Written only from the two PDFs (Problem Statement + Rule Language), NOT from app/.
It takes events in seq order plus the ground-truth compiled rules and returns the
one expected response for each event. The test runner compares the service with it.

Spec gap (the PDFs do not say how several matched rules combine). ASSUMPTION A1:
  final decision = most severe matched (DECLINE > HOLD > APPROVE);
  reason_codes   = reasons of all matched rules, evaluation order, without NONE,
                   de-duplicated; ["NONE"] if that leaves nothing.
Main nights are built so at most one rule matches, so they do not depend on A1.
"""

from __future__ import annotations

import unicodedata
from datetime import date, datetime

OUT = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
IN = ("SALARY_CREDIT", "REMITTANCE_IN")
SEV = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}

EVENT_FIELDS = {
    "event." + p
    for p in (
        "type amount account_id customer.id customer.segment customer.age_band "
        "customer.account_age_days customer.last_active_days customer.avg_monthly_out "
        "customer.home_geo geo device_id rail memo counterparty.account_id counterparty.bank "
        "counterparty.name counterparty.first_seen agent_id card_id merchant.id merchant.category "
        "merchant.country entry_mode biller_category source source_country success old_device_id "
        "new_device_id method beneficiary.account_id beneficiary.bank beneficiary.name ref_seq verdict"
    ).split()
}

BUILTINS = {
    "account.balance",
    "txn.hour",
    "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new",
    "counterparty.first_seen_days",
    "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}


def _isint(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _fail(e):
    return get(e, "success") is False


def _okl(e):
    return get(e, "success") is True


def _feat(kind, types, key, win=None, inc=False, filt=None, field=None):
    return {"kind": kind, "types": tuple(types), "key": key, "win": win, "inc": inc, "filt": filt, "field": field}


ACC, CUS, CARD, DEV, CP = "account_id", "customer.id", "card_id", "device_id", "counterparty.account_id"

FEATURES = {
    "f.agents_90m": _feat("distinct", ["MFS_CASHOUT"], ACC, 90, inc=True, field="agent_id"),
    "f.bills_20m": _feat("count", ["BILL_PAY"], ACC, 20),
    "f.card_30m": _feat("count", ["CARD_TXN"], CARD, 30),
    "f.card_cnt_5m": _feat("count", ["CARD_TXN"], CARD, 5),
    "f.card_count_10m": _feat("count", ["CARD_TXN"], CARD, 10),
    "f.card_max_120m": _feat("max", ["CARD_TXN"], CARD, 120, inc=True),
    "f.card_max_30m": _feat("max", ["CARD_TXN"], CARD, 30),
    "f.card_txn_15m": _feat("count", ["CARD_TXN"], CARD, 15),
    "f.cash_count_60m": _feat("count", ["MFS_CASHOUT"], CUS, 60),
    "f.cash_max_45m": _feat("max", ["MFS_CASHOUT"], ACC, 45),
    "f.cashouts_10m": _feat("count", ["MFS_CASHOUT"], ACC, 10),
    "f.cp_senders_30m": _feat("distinct", ["TRANSFER"], CP, 30, inc=True, field="account_id"),
    "f.cust_amt_60m": _feat("sum", ["TRANSFER", "LOGIN"], CUS, 60),
    "f.dev_big_60m": _feat(
        "count", ["TRANSFER", "MFS_CASHOUT"], DEV, 60, filt=lambda e: _isint(get(e, "amount")) and get(e, "amount") >= 10000
    ),
    "f.dev_fail_30m": _feat("count", ["LOGIN"], DEV, 30, filt=_fail),
    "f.dev_people_60m": _feat("distinct", ["LOGIN", "TRANSFER"], DEV, 60, field="customer.id"),
    "f.devices_60m": _feat("distinct", ["LOGIN"], CUS, 60, field="device_id"),
    "f.failed_25m": _feat("count", ["LOGIN"], CUS, 25, filt=_fail),
    "f.last_memo": _feat("last", ["TRANSFER"], ACC, field="memo"),
    "f.last_out_memo": _feat("last", ["TRANSFER", "MFS_CASHOUT"], ACC, field="memo"),
    "f.last_reset_method": _feat("last", ["PASSWORD_RESET"], CUS, field="method"),
    "f.mins_since_device_change": _feat("mins", ["DEVICE_CHANGE"], CUS),
    "f.mins_since_fail": _feat("mins", ["LOGIN"], CUS, filt=_fail),
    "f.mins_since_login": _feat("mins", ["LOGIN"], CUS, filt=_okl),
    "f.mins_since_out": _feat("mins", OUT, ACC),
    "f.mins_since_reset": _feat("mins", ["PASSWORD_RESET"], CUS),
    "f.mins_since_sim_swap": _feat("mins", ["SIM_SWAP"], CUS),
    "f.new_device": _feat("last", ["DEVICE_CHANGE"], CUS, field="new_device_id"),
    "f.out_cnt_60m": _feat("count", OUT, ACC, 60),
    "f.out_new_sum_90m": _feat(
        "sum", ["TRANSFER"], ACC, 90, filt=lambda e: get(e, "counterparty.first_seen") is None
    ),
    "f.out_sum_30m_inc": _feat("sum", OUT, ACC, 30, inc=True),
    "f.payers_60m": _feat("distinct", ["TRANSFER"], CP, 60, field="account_id"),
    "f.senders_15m": _feat("distinct", ["TRANSFER"], CP, 15, inc=True, field="account_id"),
    "f.senders_to_cp_60m": _feat("distinct", ["TRANSFER"], CP, 60, inc=True, field="account_id"),
    "f.small_card_10m": _feat(
        "count", ["CARD_TXN"], CARD, 10, filt=lambda e: _isint(get(e, "amount")) and get(e, "amount") <= 100
    ),
    "f.tr_max_60m": _feat("max", ["TRANSFER"], ACC, 60),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = _feat("count", ["LOGIN"], CUS, _n, filt=_fail)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = _feat("count", OUT, ACC, _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = _feat("sum", OUT, ACC, _n)
assert len(FEATURES) == 49, len(FEATURES)

KEYWORDS = EVENT_FIELDS | BUILTINS | set(FEATURES)


_SCHEMA = {
    "TRANSFER": "customer account_id amount rail device_id geo counterparty memo",
    "MFS_CASHOUT": "customer account_id amount agent_id geo memo",
    "CARD_TXN": "customer account_id amount card_id merchant entry_mode",
    "BILL_PAY": "customer account_id amount biller_category",
    "SALARY_CREDIT": "customer account_id amount source",
    "REMITTANCE_IN": "customer account_id amount source_country",
    "LOGIN": "customer device_id geo success",
    "DEVICE_CHANGE": "customer old_device_id new_device_id",
    "PASSWORD_RESET": "customer device_id method",
    "BENEFICIARY_ADD": "customer beneficiary",
    "SIM_SWAP": "customer",
    "ANALYST_VERDICT": "ref_seq verdict",
}


def get(ev, path):
    """Value of a field the event's type really has (unlisted extra fields are ignored), None when absent/null."""
    if path != "type" and path.split(".")[0] not in _SCHEMA.get(ev.get("type"), "").split():
        return None
    cur = ev
    for p in path.split("."):
        if not isinstance(cur, dict) or p not in cur:
            return None
        cur = cur[p]
    return cur


def _t(ev):
    return datetime.fromisoformat(ev["ts"])


def _jt(v):
    """JSON type tag: booleans are not numbers."""
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "num"
    if isinstance(v, str):
        return "str"
    return type(v).__name__


def _same(a, b):
    return _jt(a) == _jt(b) and a == b


def feature(name, ev, hist):
    d = FEATURES[name]
    k = get(ev, d["key"])
    if k is None:
        return None
    now = _t(ev)

    def ok(e):
        if e.get("type") not in d["types"]:
            return False
        ek = get(e, d["key"])
        if ek is None or not _same(ek, k):
            return False
        if d["win"] is not None:
            dt = (now - _t(e)).total_seconds()
            if dt < 0 or dt > d["win"] * 60:
                return False
        if d["filt"] is not None and not d["filt"](e):
            return False
        return True

    evs = [e for e in hist if ok(e)]
    if d["inc"] and ok(ev):
        evs.append(ev)
    kind = d["kind"]
    if kind == "count":
        return len(evs)
    if kind == "distinct":
        vals = set()
        for e in evs:
            v = get(e, d["field"])
            if v is not None:
                vals.add((_jt(v), v))
        return len(vals)
    if kind == "sum":
        return sum(get(e, "amount") for e in evs if _isint(get(e, "amount")))
    if kind == "max":
        xs = [get(e, "amount") for e in evs if _isint(get(e, "amount"))]
        return max(xs) if xs else None
    if kind == "last":
        return get(evs[-1], d["field"]) if evs else None
    if kind == "mins":
        return int((now - _t(evs[-1])).total_seconds() // 60) if evs else None
    raise AssertionError(kind)


def evaluate(cond, read):
    if "all" in cond:
        return all(evaluate(c, read) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, read) for c in cond["any"])
    if "not" in cond:
        return not evaluate(cond["not"], read)
    v = read(cond["fact"])
    op = cond["op"]
    x = cond.get("value")
    if op == "is_missing":
        return v is None
    if v is None:
        return False
    if op == "eq":
        return _same(v, x)
    if op == "neq":
        return _jt(v) == _jt(x) and v != x
    if op in ("gt", "gte", "lt", "lte"):
        if not _isint(v) or not _isint(x):
            return False
        return {"gt": v > x, "gte": v >= x, "lt": v < x, "lte": v <= x}[op]
    if op in ("in", "not_in"):
        if not isinstance(x, list):
            return False
        hit = any(_same(v, e) for e in x)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(v, str) or not isinstance(x, list):
            return False
        nv = unicodedata.normalize("NFC", v).lower()
        return any(isinstance(e, str) and unicodedata.normalize("NFC", e).lower() in nv for e in x)
    return False


def leaf_facts(cond, out):
    if "fact" in cond:
        if cond["fact"] not in out:
            out.append(cond["fact"])
    else:
        for key in ("all", "any"):
            for c in cond.get(key, []):
                leaf_facts(c, out)
        if "not" in cond:
            leaf_facts(cond["not"], out)


class Oracle:
    """One night. Feed valid, non-duplicate events in seq order with process()."""

    def __init__(self, truth_rulesets):
        self.truth = truth_rulesets  # version -> ruleset with when/then/stop per rule
        self.bal = {}
        self.frozen = set()
        self.holds = {}
        self.hold_used = {}
        self.fraud = set()
        self.hist = []
        self.by_seq = {}
        self.cap = 0
        self.rules = None
        self.last_matched = []

    # ---- facts -------------------------------------------------------------
    def _builtin(self, name, ev):
        typ = ev["type"]
        out = typ in OUT
        if name == "account.balance":
            return self.bal.get(ev.get("account_id")) if out else None
        if name == "txn.hour":
            return _t(ev).hour if out else None
        if name == "txn.geo_is_home":
            if not out or get(ev, "geo") is None:  # cards and bills carry no geo
                return None
            return ev["geo"] == get(ev, "customer.home_geo")
        if name == "txn.amount_pct_of_monthly_avg":
            return (ev["amount"] * 100) // max(1, get(ev, "customer.avg_monthly_out") or 0) if out else None
        if typ != "TRANSFER":
            return None
        fs = get(ev, "counterparty.first_seen")
        if name == "counterparty.is_new":
            return fs is None
        if name == "counterparty.first_seen_days":
            return None if fs is None else (_t(ev).date() - date.fromisoformat(fs)).days
        cp = get(ev, "counterparty.account_id")
        if name == "counterparty.confirmed_fraud":
            return cp in self.fraud
        if name == "counterparty.mins_since_beneficiary_add":
            cust = get(ev, "customer.id")
            for e in reversed(self.hist):
                if (
                    e["type"] == "BENEFICIARY_ADD"
                    and get(e, "customer.id") == cust
                    and get(e, "beneficiary.account_id") == cp
                ):
                    return int((_t(ev) - _t(e)).total_seconds() // 60)
            return None
        raise AssertionError(name)

    def fact(self, name, ev):
        if name in EVENT_FIELDS:
            return get(ev, name[len("event."):])
        if name in BUILTINS:
            return self._builtin(name, ev)
        if name in FEATURES:
            return feature(name, ev, self.hist)
        return None  # not in the keyword table -> missing

    # ---- pipeline ----------------------------------------------------------
    def process(self, ev):
        typ = ev["type"]
        body = self._process(ev)
        self.hist.append(ev)
        self.by_seq[ev["seq"]] = ev
        return 200, body

    def _process(self, ev):
        typ = ev["type"]
        if typ == "SESSION_START":
            cfg = ev["config"]
            self.cap = cfg["hold_capacity_per_hour"]
            self.bal = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
            self.rules = self.truth[cfg["rules"]["version"]]
            return dict(ACK)
        if typ == "RULES_UPDATE":
            self.rules = self.truth[ev["rules"]["version"]]
            return dict(ACK)
        if typ == "ANALYST_VERDICT":
            h = self.holds.get(ev["ref_seq"])
            if h is not None and h["open"]:
                h["open"] = False
                if ev["verdict"] == "FRAUD":
                    self.bal[h["acc"]] += h["amount"]
                elif h["rail"] == "INTERNAL":
                    self.bal[h["cp"]] += h["amount"]
            src = self.by_seq.get(ev["ref_seq"])
            if ev["verdict"] == "FRAUD" and src is not None and src["type"] == "TRANSFER":
                self.fraud.add(src["counterparty"]["account_id"])
            return dict(ACK)
        if typ in IN:
            self.bal[ev["account_id"]] += ev["amount"]
            return {
                "decision": "APPROVE",
                "reason_codes": ["NONE"],
                "matched_rules": [],
                "actions": [],
                "balance_after": self.bal[ev["account_id"]],
            }
        if typ not in OUT:
            return dict(ACK)

        acc, amount = ev["account_id"], ev["amount"]
        if acc in self.frozen:
            return self._sys("ACCOUNT_FROZEN", acc)
        if self.bal[acc] < amount:
            return self._sys("INSUFFICIENT_FUNDS", acc)

        rules = sorted((r for r in self.rules["rules"] if r["enabled"]), key=lambda r: (r["priority"], r["id"]))
        names = []
        for r in rules:
            leaf_facts(r["when"], names)
        cache = {}

        def read(n):
            if n not in cache:
                cache[n] = self.fact(n, ev)
            return cache[n]

        facts = {n: read(n) for n in names if n in BUILTINS or n in FEATURES}

        matched = []
        for r in rules:
            if evaluate(r["when"], read):
                matched.append(r)
                if r["stop"]:
                    break
        self.last_matched = [r["id"] for r in matched]
        if not matched:
            decision = self.rules["default"]["decision"]
            reasons = [self.rules["default"]["reason"]]
        else:
            decision = max((r["then"]["decision"] for r in matched), key=SEV.get)
            reasons = []
            for r in matched:
                rc = r["then"]["reason"]
                if rc != "NONE" and rc not in reasons:
                    reasons.append(rc)
            reasons = reasons or ["NONE"]

        if decision == "HOLD":
            hour = ev["ts"][:13]
            if self.hold_used.get(hour, 0) >= self.cap:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.hold_used[hour] = self.hold_used.get(hour, 0) + 1

        actions = []
        if decision == "DECLINE" and any(
            r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") for r in matched
        ):
            actions = [{"type": "FREEZE", "account_id": acc}]
            self.frozen.add(acc)

        internal = typ == "TRANSFER" and ev.get("rail") == "INTERNAL"
        if decision == "APPROVE":
            self.bal[acc] -= amount
            if internal:
                self.bal[ev["counterparty"]["account_id"]] += amount
        elif decision == "HOLD":
            self.bal[acc] -= amount
            self.holds[ev["seq"]] = {
                "open": True,
                "acc": acc,
                "amount": amount,
                "rail": ev.get("rail"),
                "cp": get(ev, "counterparty.account_id"),
            }
        return {
            "decision": decision,
            "reason_codes": reasons,
            "matched_rules": [r["id"] for r in matched],
            "actions": actions,
            "balance_after": self.bal[acc],
            "facts": facts,
        }

    def _sys(self, code, acc):
        self.last_matched = []
        return {
            "decision": "DECLINE",
            "reason_codes": [code],
            "matched_rules": [],
            "actions": [],
            "balance_after": self.bal[acc],
        }
