"""Part 4: Natural-English Rule Compiler (Rule Language §1 & §2).

Compiles spoken-English rules into exact JSON ASTs:
- Caches compiled ASTs by rule text (0ms on repeated texts)
- Uses fast LLM API (Gemini / OpenAI) in parallel when API key is configured
- Includes a deterministic pattern compiler fallback for offline testing (e.g. Night 0)
- Strictly validates compiled AST structure before accepting
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any

from app.constants import (
    BUILTIN_FACTS,
    FEATURE_KEYWORDS,
    VALID_DECISIONS,
    VALID_FRAUD_REASONS,
)
from app.models import CompiledRule, CompiledRuleset
from app.rule_parser import RuleParseError, compile_english_rule

VALID_OPS = frozenset({"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"})

SYSTEM_PROMPT = f"""You are the exact rule compiler for Night Watch (Byte City Bank).
Convert ONE natural-English fraud rule into a JSON object with this exact schema:
{{
  "when": <condition>,
  "then": {{
    "decision": "APPROVE" | "HOLD" | "DECLINE",
    "reason": "ACCOUNT_TAKEOVER" | "MULE_ACTIVITY" | "SOCIAL_ENGINEERING_SCAM" | "CARD_TESTING" | "DORMANT_REACTIVATION" | "NONE",
    "freeze": true | false
  }},
  "stop": true | false
}}

Where <condition> is one of:
- {{"fact": "<keyword>", "op": "<op>", "value": <value>}}
- {{"all": [<condition>, ...]}}
- {{"any": [<condition>, ...]}}
- {{"not": <condition>}}

Operators: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing.
For is_missing, set "value": true.

Conventions:
- Boundaries: "X or more"/"at least X" -> gte; "X or less"/"no more than X" -> lte; "more than X" -> gt; "less than X" -> lt.
- "is not equal to"/"is something other than" -> neq.
- "is one of" -> in; "is none of" -> not_in (even for 1 element).
- "contains any of these, ignoring case" -> contains_any.
- "is missing or null" -> is_missing.
- "it is not the case that ..." -> {{"not": ...}}.
- "and freeze the account" -> freeze: true (only on DECLINE, else false).
- "and don't check any further rules" -> stop: true; "and keep checking the rest" -> stop: false.
- Preserve exact types: integers as numbers, booleans as true/false, strings as exact quoted strings.
- If a rule mentions a fact/feature NOT in the Keyword Table, invent a placeholder name like "f.unknown_<slug>" so it evaluates as missing.

Allowed event.* fields:
event.type, event.amount, event.account_id, event.customer.id, event.customer.segment, event.customer.age_band,
event.customer.account_age_days, event.customer.last_active_days, event.customer.avg_monthly_out, event.customer.home_geo,
event.geo, event.device_id, event.rail, event.memo, event.counterparty.account_id, event.counterparty.bank,
event.counterparty.name, event.counterparty.first_seen, event.agent_id, event.card_id, event.merchant.id,
event.merchant.category, event.merchant.country, event.entry_mode, event.biller_category, event.source,
event.source_country, event.success, event.old_device_id, event.new_device_id, event.method,
event.beneficiary.account_id, event.beneficiary.bank, event.beneficiary.name, event.ref_seq, event.verdict.

Allowed built-in facts:
{", ".join(sorted(BUILTIN_FACTS))}

Allowed f.* features:
{", ".join(sorted(FEATURE_KEYWORDS))}

Return ONLY valid JSON. No markdown fences, no commentary.
"""


class RuleCompilationError(Exception):
    """Raised when a ruleset cannot be compiled into a valid AST."""


def _validate_condition(cond: Any, depth: int = 0) -> None:
    if depth > 10 or not isinstance(cond, dict):
        raise RuleCompilationError("Invalid condition node")
    if "fact" in cond:
        if not isinstance(cond["fact"], str) or cond.get("op") not in VALID_OPS:
            raise RuleCompilationError(f"Invalid leaf condition: {cond}")
        return
    if "all" in cond:
        if not isinstance(cond["all"], list):
            raise RuleCompilationError("all must be a list")
        for c in cond["all"]:
            _validate_condition(c, depth + 1)
        return
    if "any" in cond:
        if not isinstance(cond["any"], list):
            raise RuleCompilationError("any must be a list")
        for c in cond["any"]:
            _validate_condition(c, depth + 1)
        return
    if "not" in cond:
        _validate_condition(cond["not"], depth + 1)
        return
    raise RuleCompilationError(f"Unknown condition structure: {cond}")


def _validate_compiled_dict(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise RuleCompilationError("Compiled rule is not a JSON object")
    if "when" not in data or "then" not in data or "stop" not in data:
        raise RuleCompilationError("Missing when/then/stop in compiled rule")
    _validate_condition(data["when"])
    then = data["then"]
    if not isinstance(then, dict):
        raise RuleCompilationError("then must be an object")
    if then.get("decision") not in VALID_DECISIONS:
        raise RuleCompilationError(f"Invalid decision: {then.get('decision')}")
    if then.get("reason") not in VALID_FRAUD_REASONS:
        raise RuleCompilationError(f"Invalid reason: {then.get('reason')}")
    freeze = bool(then.get("freeze", False))
    if then["decision"] != "DECLINE":
        freeze = False
    then["freeze"] = freeze
    if not isinstance(data["stop"], bool):
        raise RuleCompilationError("stop must be boolean")
    return data


def _extract_json_from_text(raw: str) -> dict[str, Any]:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    return json.loads(raw)


def _deterministic_compile_rule(text: str) -> dict[str, Any] | None:
    """Fast offline deterministic compiler for standard spoken patterns (including Night 0).

    Returns a validated compiled dict if matched cleanly, else None to defer to LLM.
    """
    low = text.lower()

    # Extract outcome: decision
    if "decline it" in low:
        decision = "DECLINE"
    elif "hold it" in low:
        decision = "HOLD"
    elif "approve it" in low:
        decision = "APPROVE"
    else:
        return None

    # Extract outcome: reason
    reason_map = [
        ("account takeover", "ACCOUNT_TAKEOVER"),
        ("mule activity", "MULE_ACTIVITY"),
        ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
        ("card testing", "CARD_TESTING"),
        ("dormant reactivation", "DORMANT_REACTIVATION"),
        ("no fraud reason", "NONE"),
    ]
    reason = None
    for phrase, code in reason_map:
        if phrase in low:
            reason = code
            break
    if reason is None:
        return None

    freeze = ("freeze the account" in low) and (decision == "DECLINE")

    if "don't check any further rules" in low or "do not check any further rules" in low:
        stop = True
    elif "keep checking the rest" in low:
        stop = False
    else:
        return None

    # Night 0 / common ATO patterns
    sim_match = re.search(r"sim(?:'s| was| swap was| was swapped).*?(\d+)\s+minutes?\s+ago\s+or\s+less", low)
    new_payee = "payee" in low and ("never paid before" in low or "has never paid before" in low)
    amt_gte = re.search(r"amount is (?:at least |)(\d+)(?:\s+taka)?(?:\s+or more)?", low)
    out_cnt_match = re.search(
        r"(?:sent|made) (?:at least |)(\d+)(?:\s+or more)? outgoing payments?.*?in the (\d+) minutes before this one",
        low,
    )
    failed_login_match = re.search(
        r"failed to log in (?:at least |)(\d+)(?:\s+or more)? times? in the (\d+) minutes before this event",
        low,
    )

    if sim_match and new_payee and amt_gte and out_cnt_match:
        sim_mins = int(sim_match.group(1))
        amt_val = int(amt_gte.group(1))
        out_val = int(out_cnt_match.group(1))
        out_win = int(out_cnt_match.group(2))
        return _validate_compiled_dict({
            "when": {
                "all": [
                    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": sim_mins},
                    {"fact": "counterparty.is_new", "op": "eq", "value": True},
                    {
                        "any": [
                            {"fact": "event.amount", "op": "gte", "value": amt_val},
                            {"fact": f"f.out_count_{out_win}m", "op": "gte", "value": out_val},
                        ]
                    },
                ]
            },
            "then": {"decision": decision, "reason": reason, "freeze": freeze},
            "stop": stop,
        })

    if failed_login_match and sim_match and not new_payee:
        fail_cnt = int(failed_login_match.group(1))
        fail_win = int(failed_login_match.group(2))
        sim_mins = int(sim_match.group(1))
        return _validate_compiled_dict({
            "when": {
                "all": [
                    {"fact": f"f.failed_logins_{fail_win}m", "op": "gte", "value": fail_cnt},
                    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": sim_mins},
                ]
            },
            "then": {"decision": decision, "reason": reason, "freeze": freeze},
            "stop": stop,
        })

    return None


class RuleCompiler:
    """Compiles spoken-English rulesets into CompiledRuleset with caching & parallel LLM calls."""

    def __init__(self) -> None:
        self._cache: dict[str, dict[str, Any]] = {}
        self._provider = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
        self._gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
        self._gemini_model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
        self._openai_key = os.getenv("OPENAI_API_KEY", "").strip()
        self._openai_model = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip()
        self._timeout = float(os.getenv("LLM_TIMEOUT_SECONDS", "5.0"))

    async def compile_ruleset(self, raw_ruleset: dict[str, Any]) -> CompiledRuleset:
        version = raw_ruleset["version"]
        default_block = raw_ruleset["default"]
        raw_rules = raw_ruleset.get("rules", [])

        enabled_tasks = []
        rule_metas = []
        for r in raw_rules:
            rule_metas.append(r)
            if r.get("enabled", True):
                enabled_tasks.append(self._compile_single_rule(r["text"]))
            else:
                # Disabled rules are skipped completely (Rule Language §1.2)
                enabled_tasks.append(self._noop_rule())

        compiled_dicts = await asyncio.gather(*enabled_tasks)

        compiled_rules: list[CompiledRule] = []
        for meta, cdict in zip(rule_metas, compiled_dicts):
            if not meta.get("enabled", True):
                compiled_rules.append(
                    CompiledRule(
                        id=meta["id"],
                        priority=meta["priority"],
                        enabled=False,
                        when={"any": []},
                        decision="APPROVE",
                        reason="NONE",
                        freeze=False,
                        stop=False,
                    )
                )
            else:
                compiled_rules.append(
                    CompiledRule(
                        id=meta["id"],
                        priority=meta["priority"],
                        enabled=True,
                        when=cdict["when"],
                        decision=cdict["then"]["decision"],
                        reason=cdict["then"]["reason"],
                        freeze=bool(cdict["then"].get("freeze", False)),
                        stop=bool(cdict["stop"]),
                    )
                )

        return CompiledRuleset(
            version=version,
            default_decision=default_block["decision"],
            default_reason=default_block["reason"],
            rules=compiled_rules,
        )

    async def _noop_rule(self) -> dict[str, Any]:
        return {}

    async def _compile_single_rule(self, text: str) -> dict[str, Any]:
        if text in self._cache:
            return self._cache[text]

        # 1. Fast 0ms deterministic parser (Rule Language §1.7 + full Keyword Table)
        try:
            parsed = compile_english_rule(text)
            validated = _validate_compiled_dict(parsed)
            self._cache[text] = validated
            return validated
        except (RuleParseError, RuleCompilationError):
            pass

        # 2. LLM fallback with 1 fast retry for any unexpected phrasing
        llm_fn = None
        if self._provider == "gemini" and self._gemini_key:
            llm_fn = self._call_gemini
        elif self._provider == "openai" and self._openai_key:
            llm_fn = self._call_openai

        if llm_fn is not None:
            last_err: Exception | None = None
            for _attempt in range(2):
                try:
                    result = await llm_fn(text)
                    validated = _validate_compiled_dict(result)
                    self._cache[text] = validated
                    return validated
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
            raise RuleCompilationError(f"LLM compilation failed after retry: {last_err}")

        # 3. Secondary simple deterministic fallback
        det = _deterministic_compile_rule(text)
        if det is not None:
            self._cache[text] = det
            return det

        raise RuleCompilationError(
            "Rule text could not be parsed deterministically and no LLM API key is configured."
        )

    async def _call_gemini(self, text: str) -> dict[str, Any]:
        import httpx

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self._gemini_model}:generateContent?key={self._gemini_key}"
        )
        payload = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
            },
        }
        per_attempt_timeout = min(self._timeout, 3.0)
        async with httpx.AsyncClient(timeout=per_attempt_timeout) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code != 200:
                raise RuleCompilationError(f"Gemini API error {resp.status_code}: {resp.text}")
            data = resp.json()
            raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
            return _extract_json_from_text(raw_text)

    async def _call_openai(self, text: str) -> dict[str, Any]:
        import httpx

        url = "https://api.openai.com/v1/chat/completions"
        headers = {"Authorization": f"Bearer {self._openai_key}"}
        payload = {
            "model": self._openai_model,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
        }
        per_attempt_timeout = min(self._timeout, 3.0)
        async with httpx.AsyncClient(timeout=per_attempt_timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code != 200:
                raise RuleCompilationError(f"OpenAI API error {resp.status_code}: {resp.text}")
            data = resp.json()
            raw_text = data["choices"][0]["message"]["content"]
            return _extract_json_from_text(raw_text)
