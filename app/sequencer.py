"""Part 3: Per-Session Sequencer, Out-of-Order Buffer, Gap Timeout & Idempotency.

Handles:
- Strict seq ordering (1..N) per session_id
- Rush-hour concurrency (up to ~30 simultaneous requests serialized cleanly per session)
- Duplicate deliveries (exact cached response) & PAYLOAD_MISMATCH (409)
- Dropped events via gap_timeout_ms (1500ms) & STALE_SEQ (409)
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from typing import Any, Awaitable, Callable

from app.constants import MONEY_TYPES, ack_response
from app.models import ProcessedRecord, SessionState, WaitingEvent

log = logging.getLogger("nightwatch.sequencer")

EventProcessor = Callable[[SessionState, dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]]


def canonicalize_payload(event: dict[str, Any]) -> str:
    """Canonical JSON of the event for duplicate detection.

    received_at is left out: it is when the bank's server got this copy, so a re-delivered copy of the same
    event may carry a different one ("no rule and no pipeline step uses it", Problem Statement §7.2).
    """
    body = {k: v for k, v in event.items() if k != "received_at"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class SessionSequencer:
    """Manages isolated sessions and enforces ordered, idempotent event processing."""

    def __init__(self, processor: EventProcessor) -> None:
        self.sessions: dict[str, SessionState] = {}
        self._processor = processor
        self._session_lock = asyncio.Lock()
        self._gap_tasks: set[asyncio.Task[None]] = set()
        # Requests inside /decide that have not reached their session yet (main.py keeps this count).
        # Under load they can lag; a gap is not given up while they may still carry the missing seq.
        self.intake = 0
        # How far the event loop runs behind (decaying max, main.py measures it). A busy loop means requests that
        # were already sent can still be waiting to be read, so a gap is given up later (see _on_gap_timeout).
        self.loop_lag = 0.0

    async def handle_event(self, event: dict[str, Any], arrived_at: float | None = None) -> tuple[int, dict[str, Any]]:
        session_id: str = event["session_id"]
        seq: int = event["seq"]
        ev_type: str = event["type"]
        payload_canon = canonicalize_payload(event)

        # Create session on first SESSION_START. A lock so two copies of seq 1
        # cannot build two ledgers and then overwrite each other.
        if ev_type == "SESSION_START":
            async with self._session_lock:
                if session_id not in self.sessions:
                    cfg = event["config"]
                    session = SessionState(
                        session_id=session_id,
                        night_start=cfg["night_start"],
                        night_end=cfg["night_end"],
                        hold_capacity_per_hour=cfg["hold_capacity_per_hour"],
                        gap_timeout_ms=cfg["gap_timeout_ms"],
                        accounts={acc["account_id"]: acc["balance"] for acc in cfg["accounts"]},
                        account_owner={acc["account_id"]: acc["customer_id"] for acc in cfg["accounts"]},
                    )
                    self.sessions[session_id] = session

        session = self.sessions[session_id]
        wait_future: asyncio.Future[tuple[int, dict[str, Any]]] | None = None
        # When this seq first reached us: money events may wait for a ruleset still being compiled,
        # and must still answer inside the grader's 8 s.
        session.arrival.setdefault(seq, arrived_at if arrived_at is not None else asyncio.get_running_loop().time())

        async with session.lock:
            # 1. Duplicate check against already processed events
            if seq in session.processed:
                rec = session.processed[seq]
                if rec.payload_canonical == payload_canon:
                    return rec.status_code, copy.deepcopy(rec.response_body)
                return 409, {"error": "PAYLOAD_MISMATCH"}

            # 2. Stale seq check (night has already moved past this seq without it)
            if seq < session.next_expected_seq:
                return 409, {"error": "STALE_SEQ"}

            # 3. Duplicate check against currently buffered out-of-order events
            if seq in session.waiting:
                existing = session.waiting[seq]
                if existing.payload_canonical != payload_canon:
                    return 409, {"error": "PAYLOAD_MISMATCH"}
                wait_future = existing.future
            elif seq == session.next_expected_seq:
                # 4. In-order event: process immediately and drain any ready buffered events
                status, body = await self._process_and_record(session, event, payload_canon)
                await self._drain_ready(session)
                self._reschedule_gap_timer(session)
                return status, body
            else:
                # 5. Future event (out-of-order): buffer and arm gap timer
                loop = asyncio.get_running_loop()
                fut: asyncio.Future[tuple[int, dict[str, Any]]] = loop.create_future()
                session.waiting[seq] = WaitingEvent(
                    seq=seq,
                    event=event,
                    payload_canonical=payload_canon,
                    future=fut,
                )
                self._ensure_gap_timer(session)
                wait_future = fut

        # Release lock while waiting for missing seq(s) or gap timeout.
        # Copy on the way out so two waiters cannot mutate one cached body.
        assert wait_future is not None
        status, body = await asyncio.shield(wait_future)
        return status, copy.deepcopy(body)

    async def _process_and_record(
        self,
        session: SessionState,
        event: dict[str, Any],
        payload_canon: str,
    ) -> tuple[int, dict[str, Any]]:
        seq: int = event["seq"]
        try:
            status, body = await self._processor(session, event)
        except Exception:  # noqa: BLE001 - one failing event must never stall the rest of its night
            # Without this, the seq stays "arrived but never processed": the gap timer never gives it up and
            # every later event of the night waits past the grader's 8 s. A non-money event's answer is always
            # the plain ACK; a money event gets a 500 for this one event, and the night goes on.
            log.exception("engine failed on session %s seq %s", session.session_id, seq)
            if event.get("type") in MONEY_TYPES:
                status, body = 500, {"error": "INTERNAL_ERROR"}
            else:
                status, body = 200, ack_response()
        stored = copy.deepcopy(body)
        session.processed[seq] = ProcessedRecord(
            payload_canonical=payload_canon,
            status_code=status,
            response_body=stored,
        )
        session.next_expected_seq = seq + 1
        return status, copy.deepcopy(stored)

    async def _drain_ready(self, session: SessionState) -> None:
        """Process all contiguous buffered events starting at session.next_expected_seq."""
        while session.next_expected_seq in session.waiting:
            w = session.waiting.pop(session.next_expected_seq)
            status, body = await self._process_and_record(session, w.event, w.payload_canonical)
            if not w.future.done():
                w.future.set_result((status, body))

    def _cancel_gap_timer(self, session: SessionState) -> None:
        # Bump the generation first so a callback that already left call_later
        # cannot skip a seq that a newer timer is still waiting for.
        session.gap_generation += 1
        if session.gap_timer_handle is not None:
            session.gap_timer_handle.cancel()
            session.gap_timer_handle = None

    def _ensure_gap_timer(self, session: SessionState) -> None:
        if session.gap_timer_handle is None and session.waiting:
            session.gap_generation += 1
            gen = session.gap_generation
            loop = asyncio.get_running_loop()
            # Counted from when the oldest held-back event reached us, not from now: the session lock may have
            # been busy (a money event waiting for its ruleset), and every answer must still come inside 8 s.
            now = loop.time()
            first = min(session.arrival.get(s, now) for s in session.waiting)
            delay_s = max(0.0, first + session.gap_timeout_ms / 1000.0 - now)
            session.gap_timer_handle = loop.call_later(
                delay_s,
                lambda g=gen: self._spawn_gap_timeout(session, g),
            )

    def _spawn_gap_timeout(self, session: SessionState, gen: int) -> None:
        task = asyncio.create_task(self._on_gap_timeout(session, gen))
        self._gap_tasks.add(task)
        task.add_done_callback(self._gap_tasks.discard)

    def _reschedule_gap_timer(self, session: SessionState) -> None:
        self._cancel_gap_timer(session)
        if session.waiting:
            self._ensure_gap_timer(session)

    async def _on_gap_timeout(self, session: SessionState, gen: int) -> None:
        """Give up missing seqs when gap_timeout_ms expires.

        A stale callback (the missing event arrived, or a newer timer was armed)
        must not move next_expected_seq.
        """
        async with session.lock:
            if gen != session.gap_generation:
                return
            session.gap_timer_handle = None
            if not session.waiting:
                return
            next_avail = min(session.waiting.keys())
            loop = asyncio.get_running_loop()
            missing = range(session.next_expected_seq, next_avail)
            first = min(session.arrival.get(s, loop.time()) for s in session.waiting)
            # Under load wait at most 2.5 s more: a real late copy comes >= 4 s after the give-up (Problem
            # Statement 6.2), and every held answer still comes well inside 8 s.
            hard_due = first + session.gap_timeout_ms / 1000.0 + 2.5
            # A missing seq that already reached us is only queued behind the lock: never give it up (when it is
            # processed or held back, the timer is armed again). No polling: that costs CPU exactly under load.
            # Walk whichever is smaller: the gap, or the seqs that reached us. A huge seq (no upper bound in the
            # spec) makes the gap billions long, and walking it would block the whole event loop.
            if len(missing) <= len(session.arrival):
                reached = any(s in session.arrival for s in missing)
            else:
                lo, hi = session.next_expected_seq, next_avail
                reached = any(lo <= s < hi for s in session.arrival)
            if reached:
                return
            # Server busy (requests still being read in, or the loop lagging): one more wait, to at most 2.5 s past the timeout.
            busy = self.intake > 0 or self.loop_lag > 0.05
            if busy and loop.time() < hard_due - 0.05:
                session.gap_timer_handle = loop.call_later(hard_due - loop.time(),
                                                           lambda g=gen: self._spawn_gap_timeout(session, g))
                return
            # Give up every missing seq up to the smallest buffered one.
            if next_avail > session.next_expected_seq:
                session.next_expected_seq = next_avail
            await self._drain_ready(session)
            self._reschedule_gap_timer(session)
