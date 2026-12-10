"""Data models for Night Watch sessions, compiled rules, and holds."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any


@dataclass
class CompiledRule:
    id: str
    priority: int
    enabled: bool
    when: dict[str, Any]
    decision: str
    reason: str
    freeze: bool = False
    stop: bool = False
    # Set while the rule could not be compiled (it never matches): the facts its text names are still echoed
    # in `facts` (rule_parser.hint_facts_cached), computed only when a money event uses this rule.
    echo_text: str = ""


@dataclass
class CompiledRuleset:
    version: str
    default_decision: str
    default_reason: str
    rules: list[CompiledRule] = field(default_factory=list)

    def enabled_rules_sorted(self) -> list[CompiledRule]:
        """Lower priority evaluated first; ties broken by id ascending code-point order."""
        return sorted(
            (r for r in self.rules if r.enabled),
            key=lambda r: (r.priority, r.id),
        )


@dataclass
class HoldRecord:
    seq: int
    account_id: str
    amount: int
    rail: str | None = None
    counterparty_account_id: str | None = None
    is_open: bool = True


@dataclass
class ProcessedRecord:
    payload_canonical: str
    status_code: int
    response_body: dict[str, Any]


@dataclass
class WaitingEvent:
    seq: int
    event: dict[str, Any]
    payload_canonical: str
    future: asyncio.Future[tuple[int, dict[str, Any]]]


@dataclass
class SessionState:
    session_id: str
    night_start: str = ""
    night_end: str = ""
    hold_capacity_per_hour: int = 0
    gap_timeout_ms: int = 1500

    # Bank ledger state
    accounts: dict[str, int] = field(default_factory=dict)  # account_id -> available_balance
    account_owner: dict[str, str] = field(default_factory=dict)  # account_id -> customer_id
    frozen_accounts: set[str] = field(default_factory=set)
    open_holds: dict[int, HoldRecord] = field(default_factory=dict)  # seq -> HoldRecord
    hold_count_by_hour: dict[str, int] = field(default_factory=dict)  # "YYYY-MM-DDTHH" -> count
    confirmed_fraud_payees: set[str] = field(default_factory=set)

    # Event history (every valid, non-duplicate event processed in seq order, regardless of decision)
    history: list[dict[str, Any]] = field(default_factory=list)
    events_by_seq: dict[int, dict[str, Any]] = field(default_factory=dict)

    # Active compiled ruleset
    ruleset: CompiledRuleset = field(
        default_factory=lambda: CompiledRuleset(
            version="empty",
            default_decision="APPROVE",
            default_reason="NONE",
            rules=[],
        )
    )

    # Sequencer & idempotency state
    next_expected_seq: int = 1
    processed: dict[int, ProcessedRecord] = field(default_factory=dict)
    waiting: dict[int, WaitingEvent] = field(default_factory=dict)
    gap_timer_handle: asyncio.TimerHandle | None = None
    gap_generation: int = 0
    arrival: dict[int, float] = field(default_factory=dict)  # seq -> loop time of first arrival
    rules_slot: Any = None  # app.bank_engine.RulesSlot of the live ruleset
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
