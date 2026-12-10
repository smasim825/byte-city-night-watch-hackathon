"""Which fields each event type really has (Problem Statement §7.3-7.6) and the keyword table (Rule Language §2).

"Fields that are not listed in this document may appear on any event. Ignore them."
So a rule or feature reads a field only if it belongs to that event type's schema AND
the keyword table defines it. Everything else is missing (None).
"""

from __future__ import annotations

from typing import Any

TYPE_FIELDS: dict[str, frozenset[str]] = {
    "ANALYST_VERDICT": frozenset({"ref_seq", "verdict"}),
    "BENEFICIARY_ADD": frozenset({"customer", "beneficiary"}),
    "BILL_PAY": frozenset({"customer", "account_id", "amount", "biller_category"}),
    "CARD_TXN": frozenset({"customer", "account_id", "amount", "card_id", "merchant", "entry_mode"}),
    "DEVICE_CHANGE": frozenset({"customer", "old_device_id", "new_device_id"}),
    "LOGIN": frozenset({"customer", "device_id", "geo", "success"}),
    "MFS_CASHOUT": frozenset({"customer", "account_id", "amount", "agent_id", "geo", "memo"}),
    "PASSWORD_RESET": frozenset({"customer", "device_id", "method"}),
    "REMITTANCE_IN": frozenset({"customer", "account_id", "amount", "source_country"}),
    "RULES_UPDATE": frozenset({"rules"}),
    "SALARY_CREDIT": frozenset({"customer", "account_id", "amount", "source"}),
    "SESSION_END": frozenset(),
    "SESSION_START": frozenset({"config"}),
    "SIM_SWAP": frozenset({"customer"}),
    "TRANSFER": frozenset({"customer", "account_id", "amount", "rail", "device_id", "geo", "counterparty", "memo"}),
}

SUBFIELDS: dict[str, frozenset[str]] = {
    "customer": frozenset({"id", "segment", "age_band", "account_age_days", "last_active_days",
                           "avg_monthly_out", "home_geo"}),
    "counterparty": frozenset({"account_id", "bank", "name", "first_seen"}),
    "merchant": frozenset({"id", "category", "country"}),
    "beneficiary": frozenset({"account_id", "bank", "name"}),
}

# Rule Language §2, "Event fields": the only event.* keywords a rule can read.
EVENT_KEYWORDS: frozenset[str] = frozenset(
    "event." + p
    for p in (
        "type amount account_id customer.id customer.segment customer.age_band customer.account_age_days "
        "customer.last_active_days customer.avg_monthly_out customer.home_geo geo device_id rail memo "
        "counterparty.account_id counterparty.bank counterparty.name counterparty.first_seen agent_id card_id "
        "merchant.id merchant.category merchant.country entry_mode biller_category source source_country success "
        "old_device_id new_device_id method beneficiary.account_id beneficiary.bank beneficiary.name ref_seq verdict"
    ).split()
)


def field(event: dict[str, Any], path: str) -> Any:
    """Value of a schema field of this event (e.g. 'amount', 'customer.id'), or None if absent, null or not
    part of the event type's schema."""
    if not isinstance(event, dict):
        return None
    parts = path.split(".")
    if parts == ["type"]:
        return event.get("type")
    allowed = TYPE_FIELDS.get(event.get("type"), frozenset())
    top = parts[0]
    if top not in allowed or len(parts) > 2:
        return None
    value = event.get(top)
    if len(parts) == 2:
        if top not in SUBFIELDS or parts[1] not in SUBFIELDS[top] or not isinstance(value, dict):
            return None
        value = value.get(parts[1])
    if isinstance(value, (dict, list)):
        return None  # whole blocks are not facts
    return value


def event_fact(event: dict[str, Any], keyword: str) -> Any:
    """event.<path> keyword -> value, missing (None) unless the keyword table defines it."""
    if keyword not in EVENT_KEYWORDS:
        return None
    return field(event, keyword[len("event."):])
