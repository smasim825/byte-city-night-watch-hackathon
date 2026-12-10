"""Natural-English rule compiler (Rule Language §1, §1.7, §1.8, §2).

How a rule text becomes a rule:
  1. The outcome (decision, reason, freeze, stop) is read with plain code: the desk always uses the same words.
  2. Candidates for the condition: the deterministic parser (app/rule_parser.py) and one or more LLM answers
     (Gemini, several keys and models, retries, back-off on 429).
  3. Every candidate is checked against the text: only keyword-table facts (or deliberate "undefined.*"),
     correct operator/value types, every number and every quoted string of the text used, nothing invented.
  4. A candidate is accepted when two independent sources agree (parser + LLM, or two different LLM models).
     If only one checked candidate exists in time, it is used. A rule nothing could translate never matches.
Results are cached by text and shared between nights compiling the same text at the same time.
The engine (app/bank_engine.py) answers SESSION_START / RULES_UPDATE with ACK at once and runs this in the
background; money events wait for it (inside their own 8 s), with the checked parser result as a fallback.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any

import httpx

from app.constants import BUILTIN_FACTS, FEATURE_KEYWORDS, VALID_DECISIONS, VALID_FRAUD_REASONS
from app.models import CompiledRule, CompiledRuleset
from app.rule_parser import RuleParseError, compile_english_rule
from app.schema import EVENT_KEYWORDS

log = logging.getLogger("nightwatch.compiler")

VALID_OPS = frozenset({"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"})
KEYWORDS = frozenset(EVENT_KEYWORDS | BUILTIN_FACTS | FEATURE_KEYWORDS)
NEVER: dict[str, Any] = {"any": []}  # a condition that is never true

ENUM_VALUES = frozenset({
    "NPSB", "BEFTN", "RTGS", "INTERNAL", "STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL",
    "18-25", "26-35", "36-45", "46-59", "60+", "ONLINE", "POS", "FRAUD", "LEGIT",
    "LOGIN", "DEVICE_CHANGE", "SIM_SWAP", "PASSWORD_RESET", "BENEFICIARY_ADD", "TRANSFER", "MFS_CASHOUT", "CARD_TXN",
    "BILL_PAY", "SALARY_CREDIT", "REMITTANCE_IN", "ANALYST_VERDICT",
})
# Numbers a feature's definition already contains, so the text may say them without a value in the rule.
IMPLIED_NUMBERS = {"f.small_card_10m": {"100", "10"}, "f.dev_big_60m": {"10000", "60"}}


class RuleCompilationError(Exception):
    """Raised when a ruleset cannot be compiled at all."""


# --------------------------------------------------------------------------- prompt
SYSTEM_PROMPT = r"""You compile fraud rules for Byte City Bank's real-time rule engine. Each rule was SPOKEN in English by the bank's risk desk. Translate each one into exactly one JSON rule. Precision is everything: one wrong fact name, number, operator, type or grouping makes the rule wrong.

OUTPUT: JSON only, no prose: {"rules":[{"i":<index>,"when":<condition>,"decision":"APPROVE|HOLD|DECLINE","reason":"ACCOUNT_TAKEOVER|MULE_ACTIVITY|SOCIAL_ENGINEERING_SCAM|CARD_TESTING|DORMANT_REACTIVATION|NONE","freeze":true|false,"stop":true|false}]}

CONDITION (one of):
  {"fact": <keyword>, "op": <operator>, "value": <value>}
  {"all": [<condition>, ...]}    every child is true
  {"any": [<condition>, ...]}    at least one child is true
  {"not": <condition>}

HOW THE DESK SPEAKS (it always follows these conventions):
- "X or more" / "at least X" -> gte.  "X or less" / "no more than X" -> lte.  "more than X" -> gt.  "less than X" -> lt.
- "is" / "is equal to" / "equals" -> eq.  "is not equal to" / "is something other than" -> neq (only these).
- "is one of <list>" -> in.  "is none of <list>" -> not_in (also for a list of one element). Keep every element, in order.
- "contains any of these, ignoring case: <list>" -> contains_any with the quoted strings.
- "is missing or null" -> is_missing (value true).
- "it is not the case that <...>" -> {"not": <...>} over exactly the group it covers.
- Grouping is always explicit: "both A and B", "all of these: ...", "three things: ...", a spoken list -> all; "either A or B", "any one of these: ..." -> any. Keep exactly that nesting. A plain "A, and B, and C" list in an "if" sentence is all.
- An empty list or group is said as one: "one of an empty list of values, which is never true" -> {"op":"in","value":[]}; "none of an empty list ..." -> {"op":"not_in","value":[]}; "all of an empty list of conditions are met, which is always true" -> {"all":[]}; "any of an empty list of conditions ..., which is never true" -> {"any":[]}.
- Numbers are digits exactly as said ("Taka" or "minutes" may follow). Values are JSON integers.
- Text in double quotes is an exact string value: copy it character for character (case, spaces, Bangla script). Never change its case.
- Enum values said in plain words map to the exact enum: rail NPSB|BEFTN|RTGS|INTERNAL ("sent by RTGS" -> event.rail eq "RTGS"); segment STUDENT|SALARIED|BUSINESS|ELDERLY|EXPAT_FAMILY|GENERAL ("an elderly customer" -> event.customer.segment eq "ELDERLY"); age band "18-25"|"26-35"|"36-45"|"46-59"|"60+" ("aged 60 or more" -> event.customer.age_band eq "60+"); entry mode ONLINE|POS ("used online" -> event.entry_mode eq "ONLINE", "at a point of sale" -> "POS"); verdict FRAUD|LEGIT; event types as listed below.
- Types are strict. "true"/"false" are booleans; "whether X is false" -> eq false. When the desk names a type, use exactly that JSON type: "the number 1" -> 1 (never true); "the string \"7000\"" -> "7000" (never 7000). "null" -> null.
- Outcome: decision "approve it" APPROVE / "hold it (for the analysts)" HOLD / "decline it" DECLINE. Reason "as an account takeover" ACCOUNT_TAKEOVER, "as mule activity" MULE_ACTIVITY, "as a social engineering scam" SOCIAL_ENGINEERING_SCAM, "as card testing" CARD_TESTING, "as a dormant reactivation" DORMANT_REACTIVATION, "with no fraud reason" NONE. freeze is true only when it says "freeze the account". stop is true for "don't check any further rules", false for "keep checking the rest".
- Every part of the condition is said, and nothing else. Never add a condition that is not said, never drop one, never merge two. Do not add an event-type check unless the text says the event type as a condition of its own ("it's a bill payment" -> event.type eq "BILL_PAY"). "a transfer to a payee they have never paid before" is ONLY counterparty.is_new eq true.

KEYWORDS - the only facts that exist. Use the exact names.

Event types (values of event.type): LOGIN login | DEVICE_CHANGE device change | SIM_SWAP SIM swap | PASSWORD_RESET password reset | BENEFICIARY_ADD beneficiary add (saved a new payee) | TRANSFER transfer | MFS_CASHOUT MFS cash-out | CARD_TXN card payment | BILL_PAY bill payment | SALARY_CREDIT salary credit | REMITTANCE_IN incoming remittance | ANALYST_VERDICT analyst verdict.
"Outgoing payments" always means transfers, MFS cash-outs, card payments and bill payments.

Event fields (the current event's own values):
event.type | event.amount (the amount, Taka) | event.account_id (the customer's own account, its identifier) | event.customer.id (the customer's identifier / customer ID) | event.customer.segment | event.customer.age_band | event.customer.account_age_days (days since the account was opened) | event.customer.last_active_days (days since the customer was last active before tonight) | event.customer.avg_monthly_out (the customer's average monthly outgoing amount) | event.customer.home_geo (the customer's usual city or district) | event.geo (city/district where this event was made) | event.device_id (the device used, its identifier) | event.rail | event.memo (free text the customer wrote) | event.counterparty.account_id / event.counterparty.bank / event.counterparty.name (the payee's account / bank / name) | event.counterparty.first_seen (the DATE this customer first paid this payee, or null) | event.agent_id (the identifier of the MFS agent who paid the cash out) | event.card_id (the card's identifier) | event.merchant.id (the merchant's identifier) / event.merchant.category (what the merchant sells) / event.merchant.country | event.entry_mode | event.biller_category (what kind of bill) | event.source (who paid the salary) | event.source_country (where the remittance came from) | event.success (whether the login worked) | event.old_device_id / event.new_device_id (devices before / after a device change) | event.method (how the password was reset) | event.beneficiary.account_id / event.beneficiary.bank / event.beneficiary.name (the saved payee) | event.ref_seq | event.verdict

Built-in facts (prefer these whenever the text names their meaning):
account.balance = what the customer could still spend from the account just before this event (available balance)
txn.hour = the hour on a Dhaka clock when it happened, 0-23
txn.geo_is_home = whether the event was made in exactly the customer's home city/district (boolean)
txn.amount_pct_of_monthly_avg = the amount as a percentage of the customer's average monthly outgoing amount (integer)
counterparty.is_new = whether it's a transfer to a payee this customer has never paid before (boolean)
counterparty.first_seen_days = how many days ago the customer first paid this payee
counterparty.confirmed_fraud = whether the bank's analysts have confirmed this payee as a fraudster (boolean)
counterparty.mins_since_beneficiary_add = minutes since this customer last added this payee as a beneficiary (saved payee)

Features = values over tonight's history. "Earlier" = before this event. A window "in the N minutes before this one/event" includes both ends. "counting/including this one" = the current event counts too; otherwise it does not. Pick the row whose WHAT, KEY (same account / customer / card / device / payee), WINDOW and COUNTING-THIS-ONE all match the text:
Outgoing payments of the same ACCOUNT:
  number, this one not counted: 10 min f.out_count_10m | 15 min f.out_count_15m | 20 min f.out_count_20m | 25 min f.out_count_25m | 30 min f.out_count_30m | 60 min f.out_cnt_60m
  total amount, this one not counted: 15 min f.out_sum_15m | 30 min f.out_sum_30m | 60 min f.out_sum_60m | 90 min f.out_sum_90m
  total amount in the 30 minutes INCLUDING this one: f.out_sum_30m_inc
  minutes since the latest earlier outgoing payment: f.mins_since_out
Transfers of the same ACCOUNT:
  f.out_new_sum_90m = total amount of earlier transfers to payees the customer had never paid before, 90 min
  f.tr_max_60m = largest amount among earlier transfers, 60 min
  f.last_memo = memo of the latest earlier transfer
  f.last_out_memo = memo of the latest earlier transfer or MFS cash-out
Transfers to the same PAYEE account - number of different SENDING accounts:
  15 min including this one f.senders_15m | 30 min including this one f.cp_senders_30m | 60 min including this one f.senders_to_cp_60m | 60 min NOT including this one f.payers_60m
MFS cash-outs:
  f.cashouts_10m = number of earlier MFS cash-outs of the same ACCOUNT, 10 min
  f.cash_count_60m = number of earlier MFS cash-outs of the same CUSTOMER, 60 min
  f.cash_max_45m = largest earlier MFS cash-out amount of the same account, 45 min
  f.agents_90m = number of different MFS agents among the MFS cash-outs of the same account, 90 min, including this one
Bill payments: f.bills_20m = number of earlier bill payments of the same account, 20 min
Card payments of the same CARD:
  number of earlier ones: 5 min f.card_cnt_5m | 10 min f.card_count_10m | 15 min f.card_txn_15m | 30 min f.card_30m
  f.small_card_10m = number of earlier card payments of 100 Taka or less, 10 min
  largest amount: 30 min not including this one f.card_max_30m | 120 min including this one f.card_max_120m
Logins of the same CUSTOMER:
  number of failed logins: 20 min f.failed_logins_20m | 25 min f.failed_25m | 30 min f.failed_logins_30m | 45 min f.failed_logins_45m | 60 min f.failed_logins_60m
  f.mins_since_fail = minutes since the latest failed login | f.mins_since_login = minutes since the latest successful login
  f.devices_60m = number of different devices among the customer's logins, 60 min
Same CUSTOMER: f.mins_since_sim_swap (minutes since the latest SIM swap) | f.mins_since_device_change (minutes since the latest device change) | f.new_device (the new device of the latest device change) | f.mins_since_reset (minutes since the latest password reset) | f.last_reset_method (method of the latest password reset) | f.cust_amt_60m (total amount of the customer's earlier transfers or logins, 60 min)
Same DEVICE:
  f.dev_people_60m = number of different customers among the logins or transfers on the same device, 60 min
  f.dev_big_60m = number of earlier transfers or MFS cash-outs on the same device with amount 10000 or more, 60 min
  f.dev_fail_30m = number of earlier failed logins on the same device, 30 min
"was N minutes ago or less" on a minutes-since feature -> lte N ("the SIM was swapped 60 minutes ago or less" -> f.mins_since_sim_swap lte 60).

UNDEFINED THINGS: a rule may on purpose mention something this table does not define: a risk score, a window that is not listed for that family (failed logins "in the 50 minutes before", outgoing payments "in the 45 minutes before"), a field no event has. Then write the fact as "undefined.<short_snake_case_name>" with the operator and value as said. Never substitute the nearest defined keyword.

EXAMPLES
Text: "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules."
Rule: {"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true,"stop":true}
Text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
Rule: {"when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false,"stop":false}
Text: "Hold it for the analysts as card testing when both of these are true: the amount is equal to the number 4242, and it is not the case that the merchant's country is one of these: \"BD\". Keep checking the rest."
Rule: {"when":{"all":[{"fact":"event.amount","op":"eq","value":4242},{"not":{"fact":"event.merchant.country","op":"in","value":["BD"]}}]},"decision":"HOLD","reason":"CARD_TESTING","freeze":false,"stop":false}
Text: "Decline it as mule activity when both of these are true: first, the amount is 300 Taka or more; second, either the customer's segment is equal to \"STUDENT\", or it is not the case that both the transfer is sent by NPSB and the payee is new. Keep checking the rest."
Rule: {"when":{"all":[{"fact":"event.amount","op":"gte","value":300},{"any":[{"fact":"event.customer.segment","op":"eq","value":"STUDENT"},{"not":{"all":[{"fact":"event.rail","op":"eq","value":"NPSB"},{"fact":"counterparty.is_new","op":"eq","value":true}]}}]}]},"decision":"DECLINE","reason":"MULE_ACTIVITY","freeze":false,"stop":false}
(The "not" covers only what follows "it is not the case that"; the "either ... or" around it stays outside.)
Text: "If either the memo is missing or null or the customer has failed to log in 3 or more times in the 50 minutes before this event, decline it with no fraud reason and keep checking the rest."
Rule: {"when":{"any":[{"fact":"event.memo","op":"is_missing","value":true},{"fact":"undefined.failed_logins_50m","op":"gte","value":3}]},"decision":"DECLINE","reason":"NONE","freeze":false,"stop":false}
"""


# --------------------------------------------------------------------------- text helpers
_QUOTED = re.compile(r'"([^"]*)"|“([^”]*)”')


def _norm_quotes(text: str) -> str:
    return text.replace("’", "'").replace("‘", "'")


def quoted_strings(text: str) -> list[str]:
    out = []
    for m in _QUOTED.finditer(text):
        out.append(m.group(1) if m.group(1) is not None else (m.group(2) or ""))
    return out


def _unquoted(text: str) -> str:
    return _QUOTED.sub(" ", _norm_quotes(text))


def parse_outcome(text: str) -> dict[str, Any]:
    """Decision, reason, freeze and stop from the fixed outcome words. A value is None when not certain."""
    t = _unquoted(text).lower()
    found = {
        "APPROVE": re.search(r"\b(approve|approves|approved|approving)\b", t),
        # Only the outcome form: "conditions hold" / "all of these hold" is a verb in the condition, not HOLD.
        "HOLD": re.search(r"\bhold(?:s|ing)?\s+(?:it|this|them|that|the\s+\w+)\b|\bon hold\b|\bheld\b"
                          r"|\bhold(?:s|ing)?\b[^.;:]*\banalysts?\b", t),
        "DECLINE": re.search(r"\b(decline|declines|declined|declining)\b", t),
    }
    decisions = [d for d, m in found.items() if m]
    reasons = [code for phrase, code in (
        ("account takeover", "ACCOUNT_TAKEOVER"), ("mule activity", "MULE_ACTIVITY"),
        ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"), ("card testing", "CARD_TESTING"),
        ("dormant reactivation", "DORMANT_REACTIVATION"), ("no fraud reason", "NONE")) if phrase in t]
    stop_true = bool(re.search(r"further rules?", t))
    stop_false = bool(re.search(r"keep(s|ing)? checking|check(ing)? the rest", t))
    decision = decisions[0] if len(decisions) == 1 else None
    t_free = re.sub(r"\b(?:do not|don't|dont|not|never|no|without)\s+(?:also\s+)?(?:freez\w*|froz\w*)", " ", t)
    freeze = bool(re.search(r"\bfr(ee|o)z", t_free))
    return {
        "decision": decision,
        "reason": reasons[0] if len(reasons) == 1 else None,
        "freeze": (freeze and decision == "DECLINE") if decision is not None else None,
        "stop": stop_true if stop_true != stop_false else None,
    }


# --------------------------------------------------------------------------- condition helpers
def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def clean_condition(c: Any, depth: int = 0) -> Any:
    """Normalise an LLM/parser condition (lower-case ops, integral floats -> int). Raises on bad structure."""
    if depth > 12 or not isinstance(c, dict):
        raise RuleCompilationError("condition is not an object")
    keys = [k for k in ("fact", "all", "any", "not") if k in c]
    if len(keys) != 1:
        raise RuleCompilationError(f"condition needs exactly one of fact/all/any/not: {c}"[:200])
    k = keys[0]
    if k in ("all", "any"):
        if not isinstance(c[k], list):
            raise RuleCompilationError(f"{k} must be a list")
        return {k: [clean_condition(x, depth + 1) for x in c[k]]}
    if k == "not":
        return {"not": clean_condition(c["not"], depth + 1)}
    fact, op = c.get("fact"), str(c.get("op", "")).strip().lower()
    if not isinstance(fact, str) or op not in VALID_OPS:
        raise RuleCompilationError(f"bad leaf: {c}"[:200])
    value = c.get("value")

    def fix(v: Any) -> Any:
        if isinstance(v, float) and v.is_integer():
            return int(v)
        return v

    if op == "is_missing":
        value = True
    elif op in ("in", "not_in", "contains_any"):
        if not isinstance(value, list):
            value = [value]
        value = [fix(v) for v in value]
    else:
        value = fix(value)
    return {"fact": fact.strip(), "op": op, "value": value}


def _leaves(c: dict[str, Any]):
    if "fact" in c:
        yield c
    for k in ("all", "any"):
        for x in c.get(k, []):
            yield from _leaves(x)
    if "not" in c:
        yield from _leaves(c["not"])


def canon_condition(c: Any) -> Any:
    """Order-insensitive, flattened normal form so two equivalent conditions compare equal."""
    if "fact" in c:
        fact = c["fact"] if c["fact"] in KEYWORDS else "undefined"
        return {"fact": fact, "op": c["op"], "value": None if c["op"] == "is_missing" else c["value"]}
    if "not" in c:
        return {"not": canon_condition(c["not"])}
    k = "all" if "all" in c else "any"
    kids: list[Any] = []
    for x in c[k]:
        nx = canon_condition(x)
        if isinstance(nx, dict) and k in nx:
            kids.extend(nx[k])
        else:
            kids.append(nx)
    if len(kids) == 1:
        return kids[0]
    return {k: sorted(kids, key=lambda z: json.dumps(z, sort_keys=True, ensure_ascii=False))}


def same_condition(a: Any, b: Any) -> bool:
    return json.dumps(canon_condition(a), sort_keys=True, ensure_ascii=False) == json.dumps(
        canon_condition(b), sort_keys=True, ensure_ascii=False)


def _uncompiled(c: dict[str, Any] | None) -> bool:
    """No answer for this rule (still compiling, or every candidate refused): it never matches."""
    return c is None or (c.get("source") is None and c.get("when") == NEVER)


_UNDEFINED_WINDOW = re.compile(r"^f\.unknown_(?:out_count|failed_logins|card_count)_\d+m$")


def check_condition(text: str, cond: dict[str, Any]) -> list[str]:
    """Problems of a (cleaned) condition against its text. Empty list = plausible."""
    problems: list[str] = []
    str_values: list[str] = []
    int_values: list[int] = []
    facts: list[str] = []
    for leaf in _leaves(cond):
        f, op, v = leaf["fact"], leaf["op"], leaf["value"]
        facts.append(f)
        # "undefined.*" (LLM) and the parser's window markers (f.unknown_failed_logins_50m: a window the table does
        # not define) are always missing on purpose. Any other unknown name (incl. the parser's generic
        # "f.unknown_fact" = a clause it did not understand) is a guess and is rejected.
        if f not in KEYWORDS and not f.startswith("undefined") and not _UNDEFINED_WINDOW.match(f):
            problems.append(f'fact "{f}" is not a keyword of the table (use "undefined.<name>" only for things '
                            "the table really does not define)")
        if op in ("gt", "gte", "lt", "lte") and not _is_int(v):
            problems.append(f"{f} {op} needs an integer value, got {json.dumps(v, ensure_ascii=False)}")
        if op == "contains_any" and not all(isinstance(x, str) for x in v):
            problems.append(f"{f} contains_any needs a list of strings")
        if op in ("eq", "neq") and isinstance(v, (list, dict)):
            problems.append(f"{f} {op} needs a single value")
        for x in (v if isinstance(v, list) else [v]):
            if isinstance(x, str):
                str_values.append(x)
            elif _is_int(x):
                int_values.append(x)

    # A fact whose meaning the text never names was guessed (e.g. "percentage of what they could still spend"
    # is not the monthly-average percentage, so it must read as missing).
    low = _unquoted(text).lower()
    if "txn.amount_pct_of_monthly_avg" in facts and "month" not in low:
        problems.append("txn.amount_pct_of_monthly_avg is a percentage of the MONTHLY average outgoing amount, "
                        "which the text does not mention; use undefined.<name> for any other percentage")

    quoted = quoted_strings(_norm_quotes(text))
    for q in quoted:
        if q not in str_values:
            problems.append(f'the quoted text "{q}" is not used as a value exactly as written')
    for s in str_values:
        if s not in quoted and s not in ENUM_VALUES:
            problems.append(f'the string value "{s}" is not in the text (quoted) and is not an enum value')

    text_nums = re.findall(r"\d+", _unquoted(text))
    have: set[str] = {str(abs(v)) for v in int_values}
    for s in str_values:
        have.update(re.findall(r"\d+", s))
    for f in facts:
        have.update(re.findall(r"\d+", f))
        have.update(IMPLIED_NUMBERS.get(f, set()))
    have_n = {h.lstrip("0") for h in have}
    for n in text_nums:
        if n.lstrip("0") not in have_n:
            problems.append(f"the number {n} in the text is not used")
    tset = {n.lstrip("0") for n in text_nums}
    for v in int_values:
        if str(abs(v)).lstrip("0") not in tset:
            problems.append(f"the value {v} does not appear in the text")
    return problems


# --------------------------------------------------------------------------- Gemini client
def _split_keys(*raw: str) -> list[str]:
    keys: list[str] = []
    for r in raw:
        for k in re.split(r"[\s,;]+", r or ""):
            k = k.strip()
            if k and k not in keys:
                keys.append(k)
    return keys


class LLMUnavailable(Exception):
    pass


class _Retry(Exception):
    pass


class GeminiPool:
    """Several API keys x several models, with per-(key, model) back-off after 429 and dead-model tracking."""

    def __init__(self) -> None:
        extra = [os.getenv(f"GEMINI_API_KEY_{i}", "") for i in range(1, 10)]
        self.keys = _split_keys(os.getenv("GEMINI_API_KEYS", ""), os.getenv("GEMINI_API_KEY", ""),
                                os.getenv("GOOGLE_API_KEY", ""), *extra)
        # Measured on the team key 2026-12-10 19:50: these four answered 6/6 tricky rules exactly in 3-7 s.
        # gemini-3.7/3.8-flash, flash-latest and 3.1-flash-lite were rate-limited or overloaded; 2.5-* gave 404.
        models = _split_keys(os.getenv("GEMINI_MODELS", ""))
        if not models:
            # gemini-flash-lite-latest: 6/6 with a fresh key at 20:10 (each model has its own daily quota).
            models = _split_keys("gemini-3.6-flash", "gemini-3-flash-preview", "gemini-3.5-flash",
                                 "gemini-3.5-flash-lite", "gemini-flash-lite-latest", os.getenv("GEMINI_MODEL", ""))
        self.models = models
        self.thinking = os.getenv("GEMINI_THINKING", "low").strip().lower()  # off | low | default
        # Own variable name: Render still has LLM_TIMEOUT_SECONDS=5 from the old compiler, which cut calls short.
        self.call_timeout = float(os.getenv("GEMINI_CALL_TIMEOUT", "12"))
        self.hedge_after = float(os.getenv("LLM_HEDGE_SECONDS", "5"))
        self.cool_until: dict[tuple[int, str], float] = {}
        self.dead_models: set[str] = set()
        self.dead_keys: set[int] = set()
        self.no_thinking: set[str] = set()
        self._rr = 0
        self._client: httpx.AsyncClient | None = None
        self.stats: dict[str, int] = {}
        self.inflight: dict[str, int] = {}
        self.last_error: dict[str, dict[str, Any]] = {}

    def _stat(self, name: str) -> None:
        self.stats[name] = self.stats.get(name, 0) + 1

    @property
    def available(self) -> bool:
        return bool(self.keys) and len(self.dead_keys) < len(self.keys) and bool(self.model_order())

    def model_order(self) -> list[str]:
        return [m for m in self.models if m not in self.dead_models]

    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.call_timeout, limits=httpx.Limits(max_connections=50))
        return self._client

    def _pick(self, model: str, busy: set[tuple[int, str]] | None = None) -> int | None:
        now = time.monotonic()
        n = len(self.keys)
        for j in range(n):
            ki = (self._rr + j) % n
            if ki in self.dead_keys or self.cool_until.get((ki, model), 0) > now or (ki, model) in (busy or ()):
                continue
            self._rr = (ki + 1) % n
            return ki
        return None

    def _gen_config(self, model: str, thinking: str | None) -> dict[str, Any]:
        cfg: dict[str, Any] = {"temperature": 0, "responseMimeType": "application/json", "maxOutputTokens": 8192}
        mode = thinking or self.thinking
        if mode != "default" and model not in self.no_thinking:
            if "2.5" in model or "2.0" in model:
                budget = 0 if mode == "off" else 512
                if "pro" in model:
                    budget = max(budget, 128)
                cfg["thinkingConfig"] = {"thinkingBudget": budget}
            elif re.search(r"gemini-[3-9]", model):
                cfg["thinkingConfig"] = {"thinkingLevel": "minimal" if mode == "off" else "low"}
        return cfg

    async def generate(self, system: str, user: str, *, prefer_model: str | None = None,
                       avoid_model: str | None = None, deadline: float | None = None,
                       thinking: str | None = None) -> tuple[str, str]:
        """Return (text, model). Models in order (preferred first), every key per model, until the deadline.
        Hedged: if an answer is slow, a second request starts on the next (key, model); the first answer wins."""
        if not self.keys:
            raise LLMUnavailable("no Gemini API key configured")
        deadline = deadline or (time.monotonic() + 30)
        last_err = "no model available"
        pending: dict[asyncio.Task[str], tuple[int, str]] = {}
        next_hedge = 0.0
        try:
            while time.monotonic() < deadline - 0.3:
                now = time.monotonic()
                if len(pending) < 2 and now >= next_hedge:
                    order = self.model_order()
                    if prefer_model in order:
                        order = [prefer_model] + [m for m in order if m != prefer_model]
                    if avoid_model in order and len(order) > 1:
                        order = [m for m in order if m != avoid_model] + [avoid_model]
                    # Spread load: each model has its own rate limit, so the least busy model goes first
                    # (stable sort: equally busy models keep their rank).
                    order.sort(key=lambda m: self.inflight.get(m, 0))
                    busy = set(pending.values())
                    flying = {m for _, m in busy}
                    order = [m for m in order if m not in flying] + [m for m in order if m in flying]
                    next_hedge = now + 0.5  # nothing free to start: look again shortly
                    for model in order:
                        ki = self._pick(model, busy)
                        if ki is None:
                            continue
                        remaining = deadline - now
                        if remaining < 0.5:
                            break
                        task = asyncio.ensure_future(
                            self._call(ki, model, system, user, min(self.call_timeout, remaining), thinking))
                        self.inflight[model] = self.inflight.get(model, 0) + 1
                        task.add_done_callback(
                            lambda _t, m=model: self.inflight.__setitem__(m, max(0, self.inflight.get(m, 1) - 1)))
                        pending[task] = (ki, model)
                        next_hedge = now + self.hedge_after
                        break
                if not pending:
                    if not self.model_order() or len(self.dead_keys) >= len(self.keys):
                        break
                    soonest = min(self.cool_until.values(), default=now + 1)
                    await asyncio.sleep(max(0.2, min(soonest - now, deadline - now - 0.3, 3)))
                    continue
                wait_for = max(0.05, min(deadline - time.monotonic(),
                                         next_hedge - time.monotonic() if len(pending) < 2 else 60))
                done, _ = await asyncio.wait(list(pending), timeout=wait_for, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    ki, model = pending.pop(task)
                    exc = task.exception()
                    if exc is None:
                        self._stat(f"ok:{model}")
                        return task.result(), model
                    last_err = str(exc)
                    next_hedge = 0.0  # a failure: try the next (key, model) right away
        finally:
            for task in pending:
                task.cancel()
        raise LLMUnavailable(last_err)

    async def _call(self, ki: int, model: str, system: str, user: str, timeout: float,
                    thinking: str | None) -> str:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": self._gen_config(model, thinking),
        }
        try:
            resp = await self.client().post(url, json=body, headers={"x-goog-api-key": self.keys[ki]},
                                            timeout=timeout)
        except httpx.TimeoutException:
            self._stat(f"timeout:{model}")
            log.warning("gemini %s key#%d timeout after %.1fs", model, ki, timeout)
            self.cool_until[(ki, model)] = time.monotonic() + 2
            raise _Retry(f"{model} timeout")
        except httpx.HTTPError as exc:
            self._stat(f"neterr:{model}")
            log.warning("gemini %s key#%d network error %s", model, ki, type(exc).__name__)
            self.cool_until[(ki, model)] = time.monotonic() + 1
            raise _Retry(f"{model} network error")
        if resp.status_code == 200:
            try:
                data = resp.json()
                parts = data["candidates"][0]["content"]["parts"]
                text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            except Exception:
                self._stat(f"badbody:{model}")
                log.warning("gemini %s key#%d unexpected body %s", model, ki, resp.text[:300])
                raise _Retry(f"{model} bad body")
            if not text.strip():
                raise _Retry(f"{model} empty answer")
            return text
        msg = resp.text[:400].replace("\n", " ")
        self._stat(f"http{resp.status_code}:{model}")
        quota = re.findall(r'"quotaId"\s*:\s*"([^"]+)"', resp.text)
        self.last_error[f"key{ki}:{model}"] = {"status": resp.status_code, "quota": quota[:3],
                                               "at": time.strftime("%H:%M:%S"), "msg": msg[:160]}
        log.warning("gemini %s key#%d HTTP %d %s", model, ki, resp.status_code, msg[:300])
        if resp.status_code == 429:
            m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', resp.text)
            wait = float(m.group(1)) if m else 20.0
            if any("PerDay" in q for q in quota):
                wait = 1800.0  # the free tier's daily quota of this key and model is used up: look again in 30 min
            self.cool_until[(ki, model)] = time.monotonic() + min(max(wait, 2.0), 1800.0)
            raise _Retry(f"{model} rate limited")
        if resp.status_code == 400 and "thinking" in resp.text.lower() and model not in self.no_thinking:
            self.no_thinking.add(model)
            raise _Retry(f"{model} thinking config rejected")
        if resp.status_code == 404:
            self.dead_models.add(model)
            raise _Retry(f"{model} not found")
        if resp.status_code in (401, 403):
            if resp.status_code == 401 or "api key" in resp.text.lower() or "API_KEY" in resp.text:
                self.dead_keys.add(ki)
            else:
                self.cool_until[(ki, model)] = time.monotonic() + 60
            raise _Retry(f"{model} auth error")
        self.cool_until[(ki, model)] = time.monotonic() + 3
        raise _Retry(f"{model} HTTP {resp.status_code}")

    async def list_models(self) -> list[str]:
        if not self.keys:
            return []
        resp = await self.client().get("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
                                       headers={"x-goog-api-key": self.keys[0]})
        data = resp.json()
        return [m.get("name", "").replace("models/", "") for m in data.get("models", [])
                if "generateContent" in m.get("supportedGenerationMethods", [])]


def _extract_json(raw: str) -> Any:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start >= 0 and end > start:
            return json.loads(raw[start:end + 1])
        raise


# --------------------------------------------------------------------------- the compiler
class Candidate:
    __slots__ = ("source", "when", "outcome", "problems")

    def __init__(self, source: str, when: Any, outcome: dict[str, Any], problems: list[str]) -> None:
        self.source, self.when, self.outcome, self.problems = source, when, outcome, problems

    @property
    def ok(self) -> bool:
        return self.when is not None and not self.problems

    def as_dict(self) -> dict[str, Any]:
        return {"source": self.source, "when": self.when, "outcome": self.outcome, "problems": self.problems}


class RuleCompiler:
    """compile_ruleset() is the full, accurate path (may take seconds); provisional_ruleset() is instant."""

    def __init__(self) -> None:
        self.llm = GeminiPool()
        self.max_llm_rounds = int(os.getenv("LLM_MAX_ROUNDS", "3"))
        self.compile_budget = float(os.getenv("COMPILE_BUDGET_SECONDS", "40"))
        self.batch_size = int(os.getenv("LLM_BATCH", "3"))
        self._cache: dict[str, dict[str, Any]] = {}
        self._inflight: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._det_cache: dict[str, Candidate] = {}
        self._partial: dict[str, dict[str, Any]] = {}  # best checked answer so far, while still compiling
        self.trace: dict[str, list[dict[str, Any]]] = {}

    # ---- deterministic -----------------------------------------------------
    def deterministic(self, text: str) -> Candidate:
        if text in self._det_cache:
            return self._det_cache[text]
        try:
            parsed = compile_english_rule(text)
            when = clean_condition(parsed["when"])
            out = {"decision": parsed["then"]["decision"], "reason": parsed["then"]["reason"],
                   "freeze": bool(parsed["then"].get("freeze")), "stop": bool(parsed["stop"])}
            cand = Candidate("parser", when, out, check_condition(text, when))
        except (RuleParseError, RuleCompilationError, KeyError, TypeError, ValueError, RecursionError,
                IndexError, AttributeError) as exc:
            cand = Candidate("parser", None, {}, [f"parser: {exc}"[:200]])
        self._det_cache[text] = cand
        return cand

    @staticmethod
    def _final_outcome(text: str, cand: Candidate | None) -> dict[str, Any]:
        """The fixed outcome words win; the candidate fills anything the words left uncertain."""
        word = parse_outcome(text)
        src = cand.outcome if cand is not None else {}
        out: dict[str, Any] = {}
        for k, default in (("decision", "APPROVE"), ("reason", "NONE"), ("freeze", False), ("stop", False)):
            v = word.get(k)
            if v is None:
                v = src.get(k)
            out[k] = default if v is None else v
        if out["decision"] not in VALID_DECISIONS:
            out["decision"] = "APPROVE"
        if out["reason"] not in VALID_FRAUD_REASONS:
            out["reason"] = "NONE"
        out["freeze"] = bool(out["freeze"]) and out["decision"] == "DECLINE"
        out["stop"] = bool(out["stop"])
        return out

    def _compiled(self, text: str, cand: Candidate | None, how: str) -> dict[str, Any]:
        out = self._final_outcome(text, cand)
        when = cand.when if cand is not None and cand.when is not None else NEVER
        return {"when": when, "then": {"decision": out["decision"], "reason": out["reason"],
                                       "freeze": out["freeze"]}, "stop": out["stop"], "how": how,
                "source": cand.source if cand is not None else None}

    # ---- LLM ---------------------------------------------------------------
    def _llm_candidates(self, texts: list[str], raw: str, source: str) -> dict[str, Candidate]:
        data = _extract_json(raw)
        items = data.get("rules") if isinstance(data, dict) else data
        if isinstance(data, dict) and "when" in data and len(texts) == 1:
            items = [dict(data, i=0)]
        if not isinstance(items, list):
            raise RuleCompilationError("LLM answer has no rules list")
        out: dict[str, Candidate] = {}
        for pos, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            idx = item.get("i", pos)
            if not isinstance(idx, int) or isinstance(idx, bool) or not 0 <= idx < len(texts) or texts[idx] in out:
                continue
            text = texts[idx]
            outcome = {k: item.get(k) for k in ("decision", "reason", "freeze", "stop")}
            if isinstance(item.get("then"), dict):
                outcome.update({k: item["then"].get(k) for k in ("decision", "reason", "freeze")})
            try:
                when = clean_condition(item.get("when"))
                out[text] = Candidate(source, when, outcome, check_condition(text, when))
            except RuleCompilationError as exc:
                out[text] = Candidate(source, None, outcome, [str(exc)[:200]])
        return out

    async def _llm_round(self, texts: list[str], deadline: float, *, avoid: str | None = None,
                         feedback: dict[str, list[str]] | None = None) -> tuple[dict[str, Candidate], str | None]:
        lines = []
        for i, t in enumerate(texts):
            entry: dict[str, Any] = {"i": i, "text": t}
            if feedback and feedback.get(t):
                entry["problems_in_a_previous_answer"] = feedback[t][:8]
            lines.append(entry)
        user = ("Compile these rules. Return {\"rules\": [...]} with exactly one entry per i.\n"
                + json.dumps(lines, ensure_ascii=False, indent=1))
        raw, model = await self.llm.generate(SYSTEM_PROMPT, user, avoid_model=avoid, deadline=deadline)
        try:
            return self._llm_candidates(texts, raw, f"llm:{model}"), model
        except (json.JSONDecodeError, RuleCompilationError) as exc:
            log.warning("unparseable LLM answer from %s: %s", model, str(exc)[:200])
            return {}, model

    # ---- one batch of texts -----------------------------------------------
    async def _compile_texts(self, texts: list[str]) -> dict[str, dict[str, Any]]:
        started = time.monotonic()
        deadline = started + self.compile_budget
        cands: dict[str, list[Candidate]] = {t: [self.deterministic(t)] for t in texts}
        decided: dict[str, dict[str, Any]] = {}

        def agreed(t: str) -> bool:
            good = [c for c in cands[t] if c.ok]
            for i, a in enumerate(good):
                for b in good[i + 1:]:
                    if a.source != b.source and same_condition(a.when, b.when):
                        decided[t] = self._compiled(t, b if b.source.startswith("llm") else a, "agreed")
                        return True
            return False

        def settle(t: str) -> None:
            """After new candidates for t: decide it when possible, else keep the best answer so far."""
            if t in decided or agreed(t):
                self._partial[t] = decided[t]
                return
            llm_ok = [c for c in cands[t] if c.ok and c.source.startswith("llm")]
            # The parser could not give a checked answer: the checked LLM answer is used at once (a second
            # model would cost seconds the first money event may not have). Only a disagreement between
            # two checked answers (parser vs LLM) goes to another round, on another model, as a tie-break.
            if llm_ok and not cands[t][0].ok:
                decided[t] = self._compiled(t, llm_ok[0], "llm-only")
                self._partial[t] = decided[t]
            elif llm_ok:
                self._partial[t] = self._compiled(t, llm_ok[0], "partial")

        models_used: list[str] = []
        rounds = 0
        while rounds < self.max_llm_rounds and self.llm.available and time.monotonic() < deadline - 1:
            need = [t for t in texts if t not in decided]
            if not need:
                break
            feedback = {t: next((c.problems for c in reversed(cands[t]) if c.source.startswith("llm")
                                 and c.problems), []) for t in need}
            avoid = models_used[-1] if models_used else None
            # Small chunks in parallel: a long answer is slow, several short ones come back together.
            size = max(1, self.batch_size)
            chunks = [need[i:i + size] for i in range(0, len(need), size)]
            async def run_chunk(chunk: list[str], avoid: str | None = avoid) -> bool:
                got, model = await self._llm_round(
                    chunk, deadline, avoid=avoid,
                    feedback=feedback if any(feedback.get(t) for t in chunk) else None)
                if model and model not in models_used:
                    models_used.append(model)
                for t, c in got.items():
                    cands[t].append(c)
                for t in chunk:
                    settle(t)  # each chunk is usable as soon as it returns
                return True

            results = await asyncio.gather(*[run_chunk(chunk) for chunk in chunks], return_exceptions=True)
            rounds += 1
            for res in results:
                if isinstance(res, BaseException):
                    log.warning("LLM round failed: %s", str(res)[:200])
            if not any(res is True for res in results):
                break
        for t in texts:
            if t in decided or agreed(t):
                continue
            llm_ok = [c for c in cands[t] if c.ok and c.source.startswith("llm")]
            if llm_ok:
                # Several checked LLM answers that disagree: majority, else the first.
                best = max(llm_ok, key=lambda c: sum(same_condition(c.when, o.when) for o in llm_ok))
                decided[t] = self._compiled(t, best, "llm-only")
            elif cands[t][0].ok:
                decided[t] = self._compiled(t, cands[t][0], "parser-only")
            else:
                decided[t] = self._compiled(t, None, "failed")
        for t in texts:
            self.trace[t] = [c.as_dict() for c in cands[t]]
            if decided[t]["how"] != "agreed":
                log.warning("rule compiled as %s after %.1fs: %s", decided[t]["how"], time.monotonic() - started,
                            t[:160])
        return decided

    async def compile_texts(self, texts: list[str]) -> dict[str, dict[str, Any]]:
        """Compile unique texts, sharing work with any other night compiling the same text right now."""
        result: dict[str, dict[str, Any]] = {}
        mine: list[str] = []
        waits: dict[str, asyncio.Future[dict[str, Any]]] = {}
        loop = asyncio.get_running_loop()
        for t in dict.fromkeys(texts):
            if t in self._cache:
                result[t] = self._cache[t]
            elif t in self._inflight:
                waits[t] = self._inflight[t]
            else:
                self._inflight[t] = loop.create_future()
                mine.append(t)
        if mine:
            try:
                done = await self._compile_texts(mine)
            except Exception as exc:  # never leave other nights waiting forever
                log.exception("compile batch crashed: %s", exc)
                done = {}
                for t in mine:
                    d = self.deterministic(t)
                    done[t] = self._compiled(t, d if d.ok else None, "failed")
            for t in mine:
                self._partial.pop(t, None)
                if done[t]["how"] != "failed":
                    self._cache[t] = done[t]
                fut = self._inflight.pop(t)
                if not fut.done():
                    fut.set_result(done[t])
                result[t] = done[t]
        for t, fut in waits.items():
            result[t] = await asyncio.shield(fut)
        return result

    # ---- rulesets ----------------------------------------------------------
    @staticmethod
    def _build(raw: dict[str, Any], compiled: dict[str, dict[str, Any]]) -> CompiledRuleset:
        default = raw.get("default") if isinstance(raw.get("default"), dict) else {}
        rules: list[CompiledRule] = []
        for r in raw.get("rules") or []:
            enabled = bool(r.get("enabled", True))
            c = compiled.get(r.get("text", "")) if enabled else None
            rules.append(CompiledRule(
                id=str(r.get("id")), priority=r.get("priority", 0), enabled=enabled and c is not None,
                when=c["when"] if c else NEVER, decision=c["then"]["decision"] if c else "APPROVE",
                reason=c["then"]["reason"] if c else "NONE", freeze=bool(c["then"]["freeze"]) if c else False,
                stop=bool(c["stop"]) if c else False,
                echo_text=str(r.get("text", "")) if enabled and _uncompiled(c) else ""))
        return CompiledRuleset(version=str(raw.get("version", "")),
                               default_decision=default.get("decision", "APPROVE"),
                               default_reason=default.get("reason", "NONE"), rules=rules)

    async def compile_ruleset(self, raw_ruleset: dict[str, Any]) -> CompiledRuleset:
        texts = [r.get("text", "") for r in raw_ruleset.get("rules") or [] if r.get("enabled", True)]
        compiled = await self.compile_texts(texts) if texts else {}
        return self._build(raw_ruleset, compiled)

    def provisional_ruleset(self, raw_ruleset: dict[str, Any]) -> CompiledRuleset:
        """Instant: finished results, else the best checked answer so far, else the checked deterministic parser,
        else never-match."""
        compiled: dict[str, dict[str, Any]] = {}
        for r in raw_ruleset.get("rules") or []:
            t = r.get("text", "")
            if t in self._cache:
                compiled[t] = self._cache[t]
            elif t in self._partial:
                compiled[t] = self._partial[t]
            else:
                d = self.deterministic(t)
                compiled[t] = self._compiled(t, d if d.ok else None, "provisional")
        return self._build(raw_ruleset, compiled)

    async def compile_one(self, text: str) -> dict[str, Any]:
        """For tests: the full pipeline for one text (cached)."""
        return (await self.compile_texts([text]))[text]

    async def _compile_single_rule(self, text: str) -> dict[str, Any]:
        return await self.compile_one(text)
