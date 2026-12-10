"""Part 2: Strict Request Validator (Problem Statement §7 & §8.4).

Validates incoming events before any state mutation or seq consumption.
Returns (status_code, {"error": code}) on error, or None if valid.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.constants import (
    DATE_REGEX,
    EVENT_TYPES,
    MONEY_TYPES,
    TS_REGEX,
    VALID_AGE_BANDS,
    VALID_ENTRY_MODES,
    VALID_RAILS,
    VALID_SEGMENTS,
    VALID_VERDICTS,
)
from app.models import SessionState


def _is_int(val: Any) -> bool:
    """True if val is an exact JSON integer (bool is NOT an int in JSON)."""
    return isinstance(val, int) and not isinstance(val, bool)


def _is_non_empty_str(val: Any) -> bool:
    return isinstance(val, str) and len(val) > 0


def _is_valid_ts(val: Any) -> bool:
    if not isinstance(val, str) or not TS_REGEX.match(val):
        return False
    try:
        datetime.fromisoformat(val)
        return True
    except ValueError:
        return False


def _is_valid_date(val: Any) -> bool:
    if not isinstance(val, str) or not DATE_REGEX.match(val):
        return False
    try:
        datetime.strptime(val, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _err(status: int, code: str) -> tuple[int, dict[str, str]]:
    return status, {"error": code}


def _require_fields(obj: dict[str, Any], fields: list[str]) -> tuple[int, dict[str, str]] | None:
    for f in fields:
        if f not in obj or obj[f] is None:
            return _err(400, "MISSING_FIELD")
    return None


def _validate_customer(customer: Any) -> tuple[int, dict[str, str]] | None:
    if not isinstance(customer, dict):
        return _err(400, "INVALID_FIELD")
    req = [
        "id",
        "segment",
        "age_band",
        "account_age_days",
        "last_active_days",
        "avg_monthly_out",
        "home_geo",
    ]
    missing = _require_fields(customer, req)
    if missing:
        return missing

    if not isinstance(customer["id"], str) or not isinstance(customer["home_geo"], str):
        return _err(400, "INVALID_FIELD")
    if customer["segment"] not in VALID_SEGMENTS:
        return _err(400, "INVALID_FIELD")
    if customer["age_band"] not in VALID_AGE_BANDS:
        return _err(400, "INVALID_FIELD")
    if (
        not _is_int(customer["account_age_days"])
        or customer["account_age_days"] < 0
        or not _is_int(customer["last_active_days"])
        or customer["last_active_days"] < 0
        or not _is_int(customer["avg_monthly_out"])
        or customer["avg_monthly_out"] < 0
    ):
        return _err(400, "INVALID_FIELD")
    return None


def _validate_counterparty(cp: Any) -> tuple[int, dict[str, str]] | None:
    if not isinstance(cp, dict):
        return _err(400, "INVALID_FIELD")
    for f in ("account_id", "bank", "name"):
        if f not in cp or cp[f] is None:
            return _err(400, "MISSING_FIELD")
        if not isinstance(cp[f], str):
            return _err(400, "INVALID_FIELD")
    # counterparty.first_seen: key itself is required, value is date string or null
    if "first_seen" not in cp:
        return _err(400, "MISSING_FIELD")
    if cp["first_seen"] is not None and not _is_valid_date(cp["first_seen"]):
        return _err(400, "INVALID_FIELD")
    return None


def _validate_beneficiary(ben: Any) -> tuple[int, dict[str, str]] | None:
    if not isinstance(ben, dict):
        return _err(400, "INVALID_FIELD")
    missing = _require_fields(ben, ["account_id", "bank", "name"])
    if missing:
        return missing
    if not all(isinstance(ben[f], str) for f in ("account_id", "bank", "name")):
        return _err(400, "INVALID_FIELD")
    return None


def _validate_merchant(merchant: Any) -> tuple[int, dict[str, str]] | None:
    if not isinstance(merchant, dict):
        return _err(400, "INVALID_FIELD")
    missing = _require_fields(merchant, ["id", "category", "country"])
    if missing:
        return missing
    if not all(isinstance(merchant[f], str) for f in ("id", "category", "country")):
        return _err(400, "INVALID_FIELD")
    return None


def _validate_memo(event: dict[str, Any]) -> tuple[int, dict[str, str]] | None:
    if "memo" in event and event["memo"] is not None and not isinstance(event["memo"], str):
        return _err(400, "INVALID_FIELD")
    return None


def validate_event(
    event: Any,
    sessions: dict[str, SessionState],
) -> tuple[int, dict[str, str]] | None:
    """Validate an incoming JSON event. Returns None if valid, else (status, error_body)."""
    if not isinstance(event, dict):
        return _err(400, "MALFORMED_JSON")

    # 1. Envelope required fields
    missing = _require_fields(event, ["session_id", "seq", "type", "ts", "received_at"])
    if missing:
        return missing

    if not _is_non_empty_str(event["session_id"]):
        return _err(400, "INVALID_FIELD")
    if not _is_int(event["seq"]) or event["seq"] < 1:
        return _err(400, "INVALID_FIELD")
    if not isinstance(event["type"], str):
        return _err(400, "INVALID_FIELD")
    if event["type"] not in EVENT_TYPES:
        return _err(400, "UNKNOWN_TYPE")
    if not _is_valid_ts(event["ts"]) or not _is_valid_ts(event["received_at"]):
        return _err(400, "INVALID_FIELD")
    # received_at is "never earlier than ts" (Problem Statement §7.2): earlier is an impossible value.
    if datetime.fromisoformat(event["received_at"]) < datetime.fromisoformat(event["ts"]):
        return _err(400, "INVALID_FIELD")

    ev_type: str = event["type"]
    session_id: str = event["session_id"]

    # 2. Session existence check
    if ev_type != "SESSION_START" and session_id not in sessions:
        return _err(400, "UNKNOWN_SESSION")

    # 3. Type-specific required fields & types
    if ev_type == "SESSION_START":
        missing = _require_fields(event, ["config"])
        if missing:
            return missing
        cfg = event["config"]
        if not isinstance(cfg, dict):
            return _err(400, "INVALID_FIELD")
        missing = _require_fields(
            cfg, ["night_start", "night_end", "hold_capacity_per_hour", "gap_timeout_ms", "accounts", "rules"]
        )
        if missing:
            return missing
        if not _is_valid_ts(cfg["night_start"]) or not _is_valid_ts(cfg["night_end"]):
            return _err(400, "INVALID_FIELD")
        if not _is_int(cfg["hold_capacity_per_hour"]) or cfg["hold_capacity_per_hour"] < 0:
            return _err(400, "INVALID_FIELD")
        if not _is_int(cfg["gap_timeout_ms"]) or cfg["gap_timeout_ms"] < 0:
            return _err(400, "INVALID_FIELD")
        if not isinstance(cfg["accounts"], list) or not isinstance(cfg["rules"], dict):
            return _err(400, "INVALID_FIELD")
        for acc in cfg["accounts"]:
            if not isinstance(acc, dict):
                return _err(400, "INVALID_FIELD")
            m = _require_fields(acc, ["account_id", "customer_id", "balance"])
            if m:
                return m
            if (
                not isinstance(acc["account_id"], str)
                or not isinstance(acc["customer_id"], str)
                or not _is_int(acc["balance"])
                or acc["balance"] < 0
            ):
                return _err(400, "INVALID_FIELD")
        return None

    if ev_type == "SESSION_END":
        return None

    if ev_type == "RULES_UPDATE":
        missing = _require_fields(event, ["rules"])
        if missing:
            return missing
        if not isinstance(event["rules"], dict):
            return _err(400, "INVALID_FIELD")
        return None

    if ev_type == "ANALYST_VERDICT":
        missing = _require_fields(event, ["ref_seq", "verdict"])
        if missing:
            return missing
        if not _is_int(event["ref_seq"]) or event["ref_seq"] < 1:
            return _err(400, "INVALID_FIELD")
        if event["verdict"] not in VALID_VERDICTS:
            return _err(400, "INVALID_FIELD")
        return None

    if ev_type == "SIM_SWAP":
        missing = _require_fields(event, ["customer"])
        if missing:
            return missing
        return _validate_customer(event["customer"])

    if ev_type == "LOGIN":
        missing = _require_fields(event, ["customer", "device_id", "geo", "success"])
        if missing:
            return missing
        err = _validate_customer(event["customer"])
        if err:
            return err
        if (
            not isinstance(event["device_id"], str)
            or not isinstance(event["geo"], str)
            or not isinstance(event["success"], bool)
        ):
            return _err(400, "INVALID_FIELD")
        return None

    if ev_type == "DEVICE_CHANGE":
        missing = _require_fields(event, ["customer", "old_device_id", "new_device_id"])
        if missing:
            return missing
        err = _validate_customer(event["customer"])
        if err:
            return err
        if not isinstance(event["old_device_id"], str) or not isinstance(event["new_device_id"], str):
            return _err(400, "INVALID_FIELD")
        return None

    if ev_type == "PASSWORD_RESET":
        missing = _require_fields(event, ["customer", "device_id", "method"])
        if missing:
            return missing
        err = _validate_customer(event["customer"])
        if err:
            return err
        if not isinstance(event["device_id"], str) or not isinstance(event["method"], str):
            return _err(400, "INVALID_FIELD")
        return None

    if ev_type == "BENEFICIARY_ADD":
        missing = _require_fields(event, ["customer", "beneficiary"])
        if missing:
            return missing
        err = _validate_customer(event["customer"])
        if err:
            return err
        return _validate_beneficiary(event["beneficiary"])

    # Money events: TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, SALARY_CREDIT, REMITTANCE_IN
    if ev_type in MONEY_TYPES:
        missing = _require_fields(event, ["customer", "account_id", "amount"])
        if missing:
            return missing
        err = _validate_customer(event["customer"])
        if err:
            return err
        if not isinstance(event["account_id"], str):
            return _err(400, "INVALID_FIELD")
        if not _is_int(event["amount"]) or event["amount"] <= 0:
            return _err(400, "INVALID_FIELD")

        if ev_type == "TRANSFER":
            missing = _require_fields(event, ["rail", "device_id", "geo", "counterparty"])
            if missing:
                return missing
            if (
                event["rail"] not in VALID_RAILS
                or not isinstance(event["device_id"], str)
                or not isinstance(event["geo"], str)
            ):
                return _err(400, "INVALID_FIELD")
            err = _validate_counterparty(event["counterparty"])
            if err:
                return err
            err = _validate_memo(event)
            if err:
                return err

        elif ev_type == "MFS_CASHOUT":
            missing = _require_fields(event, ["agent_id", "geo"])
            if missing:
                return missing
            if not isinstance(event["agent_id"], str) or not isinstance(event["geo"], str):
                return _err(400, "INVALID_FIELD")
            err = _validate_memo(event)
            if err:
                return err

        elif ev_type == "CARD_TXN":
            missing = _require_fields(event, ["card_id", "merchant", "entry_mode"])
            if missing:
                return missing
            if not isinstance(event["card_id"], str) or event["entry_mode"] not in VALID_ENTRY_MODES:
                return _err(400, "INVALID_FIELD")
            err = _validate_merchant(event["merchant"])
            if err:
                return err

        elif ev_type == "BILL_PAY":
            missing = _require_fields(event, ["biller_category"])
            if missing:
                return missing
            if not isinstance(event["biller_category"], str):
                return _err(400, "INVALID_FIELD")

        elif ev_type == "SALARY_CREDIT":
            missing = _require_fields(event, ["source"])
            if missing:
                return missing
            if not isinstance(event["source"], str):
                return _err(400, "INVALID_FIELD")

        elif ev_type == "REMITTANCE_IN":
            missing = _require_fields(event, ["source_country"])
            if missing:
                return missing
            if not isinstance(event["source_country"], str):
                return _err(400, "INVALID_FIELD")

        # Account existence check against session's config.accounts
        session = sessions[session_id]
        if event["account_id"] not in session.accounts:
            return _err(400, "UNKNOWN_ACCOUNT")
        # account_id is "always the account of the event's customer" (§7.4): anything else is impossible.
        owner = session.account_owner.get(event["account_id"])
        if owner is not None and owner != event["customer"]["id"]:
            return _err(400, "INVALID_FIELD")
        if ev_type == "TRANSFER" and event["rail"] == "INTERNAL":
            cp_acc = event["counterparty"]["account_id"]
            if cp_acc not in session.accounts:
                return _err(400, "UNKNOWN_ACCOUNT")

    return None
