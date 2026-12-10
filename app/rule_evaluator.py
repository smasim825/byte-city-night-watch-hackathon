"""Part 7: Rule Evaluator (Rule Language §1.2, §1.3, §1.4).

Evaluates compiled rules in strict priority order with exact JSON typing,
missing-fact semantics, Unicode NFC normalization for contains_any, and
collects response `facts` for all built-in facts and f.* features read by enabled rules.
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass
from typing import Any

from app.constants import BUILTIN_FACTS, DECISION_SEVERITY, FEATURE_KEYWORDS
from app.facts_engine import resolve_fact
from app.rule_parser import hint_facts_cached
from app.models import CompiledRuleset, SessionState


@dataclass
class EvaluationResult:
    decision: str
    reason_codes: list[str]
    matched_rules: list[str]
    should_freeze: bool
    facts: dict[str, Any]
    explanation: str


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _strict_equal(a: Any, b: Any) -> bool:
    """Strict JSON type equality: bool is NOT int."""
    if type(a) is not type(b):
        return False
    return a == b


def _normalize_text(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def _fmt_fact(value: Any) -> str:
    """Render a fact the way JSON would, without quoting plain strings."""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def collect_referenced_facts(condition: dict[str, Any], out: list[str]) -> None:
    """Collect all fact names referenced in a condition tree in traversal order."""
    if "fact" in condition:
        fact_name = condition["fact"]
        if isinstance(fact_name, str) and fact_name not in out:
            out.append(fact_name)
    elif "all" in condition:
        for child in condition["all"]:
            collect_referenced_facts(child, out)
    elif "any" in condition:
        for child in condition["any"]:
            collect_referenced_facts(child, out)
    elif "not" in condition:
        collect_referenced_facts(condition["not"], out)


def evaluate_condition(
    condition: dict[str, Any],
    session: SessionState,
    event: dict[str, Any],
    cache: dict[str, Any],
) -> bool:
    """Evaluate a condition AST node. Always returns a strict Python bool."""
    if "all" in condition:
        return all(evaluate_condition(c, session, event, cache) for c in condition["all"])

    if "any" in condition:
        return any(evaluate_condition(c, session, event, cache) for c in condition["any"])

    if "not" in condition:
        return not evaluate_condition(condition["not"], session, event, cache)

    # Leaf node: {"fact": f, "op": o, "value": v}
    fact_name = condition.get("fact", "")
    op = condition.get("op", "")
    target = condition.get("value")

    val = resolve_fact(session, event, fact_name, cache)

    if op == "is_missing":
        return val is None

    # For every operator except is_missing, missing/null fact is ALWAYS false
    if val is None:
        return False

    if op == "eq":
        if type(val) is not type(target):
            return False
        return val == target

    if op == "neq":
        if type(val) is not type(target):
            return False
        return val != target

    if op in ("gt", "gte", "lt", "lte"):
        if not _is_strict_int(val) or not _is_strict_int(target):
            return False
        if op == "gt":
            return val > target
        if op == "gte":
            return val >= target
        if op == "lt":
            return val < target
        return val <= target

    if op == "in":
        if not isinstance(target, list):
            return False
        return any(_strict_equal(val, elem) for elem in target)

    if op == "not_in":
        if not isinstance(target, list):
            return False
        return not any(_strict_equal(val, elem) for elem in target)

    if op == "contains_any":
        if not isinstance(val, str) or not isinstance(target, list):
            return False
        norm_val = _normalize_text(val)
        for elem in target:
            if isinstance(elem, str) and _normalize_text(elem) in norm_val:
                return True
        return False

    return False


def evaluate_ruleset(
    ruleset: CompiledRuleset,
    session: SessionState,
    event: dict[str, Any],
) -> EvaluationResult:
    """Evaluate the live ruleset against an event reaching Step 4 of the pipeline."""
    enabled_rules = ruleset.enabled_rules_sorted()
    cache: dict[str, Any] = {}

    # 1. Pre-collect all built-in facts and f.* features referenced by ANY enabled rule
    # (Problem Statement §8.2: every response that reached the rule engine carries these)
    referenced_names: list[str] = []
    for rule in enabled_rules:
        collect_referenced_facts(rule.when, referenced_names)
    for rule in ruleset.rules:  # rules not compiled in time: never match, but their facts are still echoed
        if getattr(rule, "echo_text", ""):
            for name in hint_facts_cached(rule.echo_text):
                if name not in referenced_names:
                    referenced_names.append(name)

    reported_facts: dict[str, Any] = {}
    for name in referenced_names:
        if name in BUILTIN_FACTS or name in FEATURE_KEYWORDS:
            reported_facts[name] = resolve_fact(session, event, name, cache)

    # 2. Evaluate rules in priority order
    matched_rules: list[str] = []
    matched_reasons: list[str] = []
    matched_decline_freeze = False
    best_decision: str | None = None

    for rule in enabled_rules:
        if evaluate_condition(rule.when, session, event, cache):
            matched_rules.append(rule.id)

            if best_decision is None or DECISION_SEVERITY[rule.decision] > DECISION_SEVERITY[best_decision]:
                best_decision = rule.decision

            if rule.decision == "DECLINE" and rule.freeze:
                matched_decline_freeze = True

            if rule.reason != "NONE" and rule.reason not in matched_reasons:
                matched_reasons.append(rule.reason)

            if rule.stop:
                break

    # 3. Determine final decision & reason_codes
    if not matched_rules:
        final_decision = ruleset.default_decision
        final_reasons = [ruleset.default_reason]
    else:
        assert best_decision is not None
        final_decision = best_decision
        final_reasons = matched_reasons if matched_reasons else ["NONE"]

    should_freeze = (final_decision == "DECLINE") and matched_decline_freeze

    # 4. Build faithful human-readable explanation
    facts_str = ", ".join(f"{k}={_fmt_fact(v)}" for k, v in reported_facts.items())
    if matched_rules:
        rules_str = ", ".join(matched_rules)
        reasons_str = ", ".join(final_reasons)
        explanation = f"{final_decision} by {rules_str} ({reasons_str})"
    else:
        explanation = f"{final_decision} by default ({final_reasons[0]})"
    if facts_str:
        explanation += f"; facts: {facts_str}."
    else:
        explanation += "."

    return EvaluationResult(
        decision=final_decision,
        reason_codes=final_reasons,
        matched_rules=matched_rules,
        should_freeze=should_freeze,
        facts=reported_facts,
        explanation=explanation,
    )
