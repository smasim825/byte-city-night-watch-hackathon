"""Part 6: Facts & Features Engine (Rule Language §1.5, §1.6, §2).

Computes:
1. Event fields (event.<path>)
2. All 8 built-in facts
3. Every f.<name> feature defined in the Keyword Table
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Any

from app.constants import BUILTIN_FACTS, FEATURE_KEYWORDS, MONEY_OUT_TYPES
from app.models import SessionState

_OUTGOING_TYPES = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})


def _parse_ts(ts_str: str) -> datetime:
    return datetime.fromisoformat(ts_str)


def get_event_field(event: dict[str, Any], dotted_path: str) -> Any:
    """Resolve event.<path> without addressing list elements. Returns None if missing."""
    if not dotted_path.startswith("event."):
        return None
    parts = dotted_path.split(".")[1:]
    cur: Any = event
    for part in parts:
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
        if cur is None:
            return None
    return cur


def _key_value(event: dict[str, Any], key_path: str) -> Any:
    """Extract a grouping key value from an event (e.g. 'account_id', 'customer.id')."""
    cur: Any = event
    for part in key_path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
        if cur is None:
            return None
    return cur


def _same_typed_value(a: Any, b: Any) -> bool:
    """Strict JSON equality (bool != int)."""
    if type(a) is not type(b):
        return False
    return a == b


def _in_window(past_ts: datetime, cur_ts: datetime, window_mins: int) -> bool:
    """Both ends of [t - W, t] included."""
    return (cur_ts - timedelta(minutes=window_mins)) <= past_ts <= cur_ts


def _mins_since(past_ts: datetime, cur_ts: datetime) -> int:
    """Whole minutes, rounded down."""
    delta_secs = (cur_ts - past_ts).total_seconds()
    return math.floor(delta_secs / 60.0)


def compute_builtin_fact(
    session: SessionState,
    event: dict[str, Any],
    fact_name: str,
) -> Any:
    """Compute one of the 8 built-in facts (Rule Language §1.5 & §2)."""
    ev_type = event.get("type")
    is_money_out = ev_type in MONEY_OUT_TYPES

    if fact_name == "account.balance":
        if not is_money_out:
            return None
        acc_id = event.get("account_id")
        return session.accounts.get(acc_id)

    if fact_name == "txn.hour":
        if not is_money_out:
            return None
        return _parse_ts(event["ts"]).hour

    if fact_name == "txn.geo_is_home":
        if not is_money_out or "geo" not in event or event["geo"] is None:
            return None
        home_geo = _key_value(event, "customer.home_geo")
        if home_geo is None:
            return None
        return event["geo"] == home_geo

    if fact_name == "txn.amount_pct_of_monthly_avg":
        if not is_money_out:
            return None
        amount = event.get("amount")
        avg = _key_value(event, "customer.avg_monthly_out")
        if amount is None or avg is None:
            return None
        return (amount * 100) // max(1, avg)

    if fact_name == "counterparty.is_new":
        if ev_type != "TRANSFER":
            return None
        cp = event.get("counterparty")
        if not isinstance(cp, dict) or "first_seen" not in cp:
            return None
        return cp["first_seen"] is None

    if fact_name == "counterparty.first_seen_days":
        if ev_type != "TRANSFER":
            return None
        cp = event.get("counterparty")
        if not isinstance(cp, dict) or cp.get("first_seen") is None:
            return None
        first_seen_date = date.fromisoformat(cp["first_seen"])
        cur_date = _parse_ts(event["ts"]).date()
        return (cur_date - first_seen_date).days

    if fact_name == "counterparty.confirmed_fraud":
        if ev_type != "TRANSFER":
            return None
        cp_acc = _key_value(event, "counterparty.account_id")
        if cp_acc is None:
            return None
        return cp_acc in session.confirmed_fraud_payees

    if fact_name == "counterparty.mins_since_beneficiary_add":
        if ev_type != "TRANSFER":
            return None
        cust_id = _key_value(event, "customer.id")
        cp_acc = _key_value(event, "counterparty.account_id")
        if cust_id is None or cp_acc is None:
            return None
        cur_ts = _parse_ts(event["ts"])
        latest_ts: datetime | None = None
        for past in reversed(session.history):
            if (
                past.get("type") == "BENEFICIARY_ADD"
                and _key_value(past, "customer.id") == cust_id
                and _key_value(past, "beneficiary.account_id") == cp_acc
            ):
                latest_ts = _parse_ts(past["ts"])
                break
        if latest_ts is None:
            return None
        return _mins_since(latest_ts, cur_ts)

    return None


def _matching_events(
    session: SessionState,
    event: dict[str, Any],
    *,
    event_types: frozenset[str],
    key_path: str,
    window_mins: int | None,
    include_current: bool,
    extra_filter: Any = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Return (has_key, matching_events). If current event lacks key_path, returns (False, [])."""
    cur_key = _key_value(event, key_path)
    if cur_key is None:
        return False, []

    cur_ts = _parse_ts(event["ts"])
    candidates: list[dict[str, Any]] = []

    def _matches(ev: dict[str, Any]) -> bool:
        if ev.get("type") not in event_types:
            return False
        ev_key = _key_value(ev, key_path)
        if ev_key is None or not _same_typed_value(ev_key, cur_key):
            return False
        if window_mins is not None:
            if not _in_window(_parse_ts(ev["ts"]), cur_ts, window_mins):
                return False
        if extra_filter is not None and not extra_filter(ev):
            return False
        return True

    for past in session.history:
        if _matches(past):
            candidates.append(past)

    if include_current and _matches(event):
        candidates.append(event)

    return True, candidates


def _distinct_count(events: list[dict[str, Any]], field_path: str) -> int:
    seen: set[tuple[type, Any]] = set()
    for ev in events:
        val = _key_value(ev, field_path)
        if val is not None:
            seen.add((type(val), val))
    return len(seen)


def _sum_amount(events: list[dict[str, Any]]) -> int:
    total = 0
    for ev in events:
        amt = ev.get("amount")
        if isinstance(amt, int) and not isinstance(amt, bool):
            total += amt
    return total


def _max_amount(events: list[dict[str, Any]]) -> int | None:
    vals = [
        ev["amount"]
        for ev in events
        if "amount" in ev and isinstance(ev["amount"], int) and not isinstance(ev["amount"], bool)
    ]
    return max(vals) if vals else None


def compute_feature(
    session: SessionState,
    event: dict[str, Any],
    feature_name: str,
) -> Any:
    """Compute any f.<name> feature from the Keyword Table (Rule Language §2)."""
    if feature_name not in FEATURE_KEYWORDS:
        return None

    cur_ts = _parse_ts(event["ts"])

    # --- Distinct counts ---
    if feature_name == "f.agents_90m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"MFS_CASHOUT"}),
            key_path="account_id", window_mins=90, include_current=True,
        )
        return _distinct_count(evs, "agent_id") if ok else None

    if feature_name == "f.cp_senders_30m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"TRANSFER"}),
            key_path="counterparty.account_id", window_mins=30, include_current=True,
        )
        return _distinct_count(evs, "account_id") if ok else None

    if feature_name == "f.dev_people_60m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"LOGIN", "TRANSFER"}),
            key_path="device_id", window_mins=60, include_current=False,
        )
        return _distinct_count(evs, "customer.id") if ok else None

    if feature_name == "f.devices_60m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"LOGIN"}),
            key_path="customer.id", window_mins=60, include_current=False,
        )
        return _distinct_count(evs, "device_id") if ok else None

    if feature_name == "f.payers_60m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"TRANSFER"}),
            key_path="counterparty.account_id", window_mins=60, include_current=False,
        )
        return _distinct_count(evs, "account_id") if ok else None

    if feature_name == "f.senders_15m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"TRANSFER"}),
            key_path="counterparty.account_id", window_mins=15, include_current=True,
        )
        return _distinct_count(evs, "account_id") if ok else None

    if feature_name == "f.senders_to_cp_60m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"TRANSFER"}),
            key_path="counterparty.account_id", window_mins=60, include_current=True,
        )
        return _distinct_count(evs, "account_id") if ok else None

    # --- Counts ---
    if feature_name == "f.bills_20m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"BILL_PAY"}),
            key_path="account_id", window_mins=20, include_current=False,
        )
        return len(evs) if ok else None

    card_count_windows = {
        "f.card_cnt_5m": 5,
        "f.card_count_10m": 10,
        "f.card_txn_15m": 15,
        "f.card_30m": 30,
    }
    if feature_name in card_count_windows:
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"CARD_TXN"}),
            key_path="card_id", window_mins=card_count_windows[feature_name], include_current=False,
        )
        return len(evs) if ok else None

    if feature_name == "f.small_card_10m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"CARD_TXN"}),
            key_path="card_id", window_mins=10, include_current=False,
            extra_filter=lambda e: isinstance(e.get("amount"), int) and not isinstance(e.get("amount"), bool) and e["amount"] <= 100,
        )
        return len(evs) if ok else None

    if feature_name == "f.cash_count_60m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"MFS_CASHOUT"}),
            key_path="customer.id", window_mins=60, include_current=False,
        )
        return len(evs) if ok else None

    if feature_name == "f.cashouts_10m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"MFS_CASHOUT"}),
            key_path="account_id", window_mins=10, include_current=False,
        )
        return len(evs) if ok else None

    if feature_name == "f.dev_big_60m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"TRANSFER", "MFS_CASHOUT"}),
            key_path="device_id", window_mins=60, include_current=False,
            extra_filter=lambda e: isinstance(e.get("amount"), int) and not isinstance(e.get("amount"), bool) and e["amount"] >= 10000,
        )
        return len(evs) if ok else None

    if feature_name == "f.dev_fail_30m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"LOGIN"}),
            key_path="device_id", window_mins=30, include_current=False,
            extra_filter=lambda e: e.get("success") is False,
        )
        return len(evs) if ok else None

    failed_login_windows = {
        "f.failed_logins_20m": 20,
        "f.failed_25m": 25,
        "f.failed_logins_30m": 30,
        "f.failed_logins_45m": 45,
        "f.failed_logins_60m": 60,
    }
    if feature_name in failed_login_windows:
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"LOGIN"}),
            key_path="customer.id", window_mins=failed_login_windows[feature_name], include_current=False,
            extra_filter=lambda e: e.get("success") is False,
        )
        return len(evs) if ok else None

    out_count_windows = {
        "f.out_count_10m": 10,
        "f.out_count_15m": 15,
        "f.out_count_20m": 20,
        "f.out_count_25m": 25,
        "f.out_count_30m": 30,
        "f.out_cnt_60m": 60,
    }
    if feature_name in out_count_windows:
        ok, evs = _matching_events(
            session, event, event_types=_OUTGOING_TYPES,
            key_path="account_id", window_mins=out_count_windows[feature_name], include_current=False,
        )
        return len(evs) if ok else None

    # --- Sums ---
    if feature_name == "f.cust_amt_60m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"TRANSFER", "LOGIN"}),
            key_path="customer.id", window_mins=60, include_current=False,
        )
        return _sum_amount(evs) if ok else None

    if feature_name == "f.out_new_sum_90m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"TRANSFER"}),
            key_path="account_id", window_mins=90, include_current=False,
            extra_filter=lambda e: _key_value(e, "counterparty.first_seen") is None,
        )
        return _sum_amount(evs) if ok else None

    if feature_name == "f.out_sum_30m_inc":
        ok, evs = _matching_events(
            session, event, event_types=_OUTGOING_TYPES,
            key_path="account_id", window_mins=30, include_current=True,
        )
        return _sum_amount(evs) if ok else None

    out_sum_windows = {
        "f.out_sum_15m": 15,
        "f.out_sum_30m": 30,
        "f.out_sum_60m": 60,
        "f.out_sum_90m": 90,
    }
    if feature_name in out_sum_windows:
        ok, evs = _matching_events(
            session, event, event_types=_OUTGOING_TYPES,
            key_path="account_id", window_mins=out_sum_windows[feature_name], include_current=False,
        )
        return _sum_amount(evs) if ok else None

    # --- Maxes ---
    if feature_name == "f.card_max_120m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"CARD_TXN"}),
            key_path="card_id", window_mins=120, include_current=True,
        )
        return _max_amount(evs) if ok else None

    if feature_name == "f.card_max_30m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"CARD_TXN"}),
            key_path="card_id", window_mins=30, include_current=False,
        )
        return _max_amount(evs) if ok else None

    if feature_name == "f.cash_max_45m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"MFS_CASHOUT"}),
            key_path="account_id", window_mins=45, include_current=False,
        )
        return _max_amount(evs) if ok else None

    if feature_name == "f.tr_max_60m":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"TRANSFER"}),
            key_path="account_id", window_mins=60, include_current=False,
        )
        return _max_amount(evs) if ok else None

    # --- Latest field values ---
    if feature_name == "f.last_memo":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"TRANSFER"}),
            key_path="account_id", window_mins=None, include_current=False,
        )
        return evs[-1].get("memo") if (ok and evs) else None

    if feature_name == "f.last_out_memo":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"TRANSFER", "MFS_CASHOUT"}),
            key_path="account_id", window_mins=None, include_current=False,
        )
        return evs[-1].get("memo") if (ok and evs) else None

    if feature_name == "f.last_reset_method":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"PASSWORD_RESET"}),
            key_path="customer.id", window_mins=None, include_current=False,
        )
        return evs[-1].get("method") if (ok and evs) else None

    if feature_name == "f.new_device":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"DEVICE_CHANGE"}),
            key_path="customer.id", window_mins=None, include_current=False,
        )
        return evs[-1].get("new_device_id") if (ok and evs) else None

    # --- Mins since ---
    if feature_name == "f.mins_since_device_change":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"DEVICE_CHANGE"}),
            key_path="customer.id", window_mins=None, include_current=False,
        )
        return _mins_since(_parse_ts(evs[-1]["ts"]), cur_ts) if (ok and evs) else None

    if feature_name == "f.mins_since_fail":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"LOGIN"}),
            key_path="customer.id", window_mins=None, include_current=False,
            extra_filter=lambda e: e.get("success") is False,
        )
        return _mins_since(_parse_ts(evs[-1]["ts"]), cur_ts) if (ok and evs) else None

    if feature_name == "f.mins_since_login":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"LOGIN"}),
            key_path="customer.id", window_mins=None, include_current=False,
            extra_filter=lambda e: e.get("success") is True,
        )
        return _mins_since(_parse_ts(evs[-1]["ts"]), cur_ts) if (ok and evs) else None

    if feature_name == "f.mins_since_out":
        ok, evs = _matching_events(
            session, event, event_types=_OUTGOING_TYPES,
            key_path="account_id", window_mins=None, include_current=False,
        )
        return _mins_since(_parse_ts(evs[-1]["ts"]), cur_ts) if (ok and evs) else None

    if feature_name == "f.mins_since_reset":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"PASSWORD_RESET"}),
            key_path="customer.id", window_mins=None, include_current=False,
        )
        return _mins_since(_parse_ts(evs[-1]["ts"]), cur_ts) if (ok and evs) else None

    if feature_name == "f.mins_since_sim_swap":
        ok, evs = _matching_events(
            session, event, event_types=frozenset({"SIM_SWAP"}),
            key_path="customer.id", window_mins=None, include_current=False,
        )
        return _mins_since(_parse_ts(evs[-1]["ts"]), cur_ts) if (ok and evs) else None

    return None


def resolve_fact(
    session: SessionState,
    event: dict[str, Any],
    fact_name: str,
    computed_cache: dict[str, Any],
) -> Any:
    """Resolve any fact (event.*, built-in, or f.*) with memoization for this event."""
    if fact_name in computed_cache:
        return computed_cache[fact_name]

    if fact_name.startswith("event."):
        val = get_event_field(event, fact_name)
    elif fact_name in BUILTIN_FACTS:
        val = compute_builtin_fact(session, event, fact_name)
    elif fact_name in FEATURE_KEYWORDS:
        val = compute_feature(session, event, fact_name)
    else:
        # Anything not in the keyword table counts as missing (Rule Language §1.5 & §1.6.5)
        val = None

    computed_cache[fact_name] = val
    return val
