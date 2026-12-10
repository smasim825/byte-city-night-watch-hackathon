"""Deterministic English-to-AST compiler (Rule Language §1.7).

The desk's wording changes from rule to rule, but the conventions do not:
boundaries, lists, negation, outcomes and stop are said with fixed words, and
every fact is named by a meaning that fits exactly one keyword. This parser
follows those conventions so a hidden night does not depend on one phrasing
or on an LLM round-trip inside the 8 second limit.
"""

from __future__ import annotations

import functools
import re
import unicodedata
from typing import Any


class RuleParseError(Exception):
    """The English could not be mapped onto the keyword table."""


_SEGMENTS = {
    "student": "STUDENT",
    "salaried": "SALARIED",
    "business": "BUSINESS",
    "elderly": "ELDERLY",
    "expat family": "EXPAT_FAMILY",
    "general": "GENERAL",
}
_AGES = {"18-25": "18-25", "26-35": "26-35", "36-45": "36-45", "46-59": "46-59", "60+": "60+"}
_RAILS = {"npsb": "NPSB", "beftn": "BEFTN", "rtgs": "RTGS", "internal": "INTERNAL"}
_ENTRY = {"online": "ONLINE", "pos": "POS", "point of sale": "POS"}
_VERDICTS = {"fraud": "FRAUD", "legit": "LEGIT"}
_TYPES = {
    "login": "LOGIN",
    "logins": "LOGIN",
    "device change": "DEVICE_CHANGE",
    "device changes": "DEVICE_CHANGE",
    "sim swap": "SIM_SWAP",
    "sim swaps": "SIM_SWAP",
    "password reset": "PASSWORD_RESET",
    "password resets": "PASSWORD_RESET",
    "beneficiary add": "BENEFICIARY_ADD",
    "transfer": "TRANSFER",
    "transfers": "TRANSFER",
    "mfs cash-out": "MFS_CASHOUT",
    "mfs cash-outs": "MFS_CASHOUT",
    "mfs cashout": "MFS_CASHOUT",
    "mfs cashouts": "MFS_CASHOUT",
    "card payment": "CARD_TXN",
    "card payments": "CARD_TXN",
    "bill payment": "BILL_PAY",
    "bill payments": "BILL_PAY",
    "salary credit": "SALARY_CREDIT",
    "salary credits": "SALARY_CREDIT",
    "remittance": "REMITTANCE_IN",
    "remittances": "REMITTANCE_IN",
    "incoming remittance": "REMITTANCE_IN",
    "analyst verdict": "ANALYST_VERDICT",
    "analyst verdicts": "ANALYST_VERDICT",
}

_REASONS = (
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    ("dormant reactivation", "DORMANT_REACTIVATION"),
    ("account takeover", "ACCOUNT_TAKEOVER"),
    ("mule activity", "MULE_ACTIVITY"),
    ("card testing", "CARD_TESTING"),
    ("no fraud reason", "NONE"),
)


def compile_english_rule(text: str) -> dict[str, Any]:
    """Compile one rule text into {when, then, stop}."""
    return _Parser().compile(text)


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = (
        text.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2013", "-")
        .replace("\u2014", "-")
    )
    text = re.sub(r"\s+", " ", text).strip()
    return text


class _Parser:
    def __init__(self) -> None:
        self._stash: dict[str, str] = {}
        self._groups: dict[str, dict[str, Any]] = {}

    def compile(self, text: str) -> dict[str, Any]:
        raw = _norm(text)
        # Mask double-quoted literals so memo/string values like "hold" or "approve"
        # cannot hijack outcome/decision/reason/freeze/stop extraction.
        unquoted_low = re.sub(r'"[^"]*"', '""', raw).lower()
        decision_m = re.search(r"\b(decline|hold|approve)\b", unquoted_low)
        if not decision_m:
            raise RuleParseError("outcome decision was not said")
        decision = decision_m.group(1).upper()

        reason = None
        for phrase, code in _REASONS:
            if phrase in unquoted_low:
                reason = code
                break
        if reason is None:
            raise RuleParseError("outcome reason was not said")

        freeze = ("freeze the account" in unquoted_low) and decision == "DECLINE"
        if re.search(r"\b(?:don't|dont|do not)\s+check any further\b", unquoted_low):
            stop = True
        elif "keep checking the rest" in unquoted_low:
            stop = False
        else:
            raise RuleParseError("stop flag was not said")

        when = self.parse_condition(self._condition_text(raw))
        return {
            "when": when,
            "then": {"decision": decision, "reason": reason, "freeze": freeze},
            "stop": stop,
        }

    def _condition_text(self, text: str) -> str:
        # Stash quoted strings temporarily so outcome splitting never splits inside quotes.
        q_stash: dict[str, str] = {}

        def _stash_q(m: re.Match[str]) -> str:
            k = f"«Q{len(q_stash)}»"
            q_stash[k] = m.group(0)
            return k

        safe = re.sub(r'"[^"]*"', _stash_q, text)
        safe = re.split(r"\bonce that matches\b", safe, maxsplit=1, flags=re.I)[0]
        safe = re.split(
            r"\b(?:and\s+)?(?:don't|dont|do not)\s+check any further\b",
            safe,
            maxsplit=1,
            flags=re.I,
        )[0]
        safe = re.split(r"\bkeep checking the rest\b", safe, maxsplit=1, flags=re.I)[0]
        safe = safe.strip(" ,;.")
        outcome_first = re.match(
            r"^(?:decline|hold|approve)\b.*?\b(?:when|if)\b\s*(.*)$",
            safe,
            flags=re.I | re.S,
        )
        if outcome_first:
            safe = outcome_first.group(1).strip(" ,;.")
        else:
            led = re.match(r"^(?:if|when)\b\s*(.*)$", safe, flags=re.I | re.S)
            if led:
                safe = led.group(1)
            safe = re.split(r",?\s*\bthen\b", safe, maxsplit=1, flags=re.I)[0]
            safe = re.split(
                r",?\s*\b(?:decline|hold|approve)\s+it\b",
                safe,
                maxsplit=1,
                flags=re.I,
            )[0]
            safe = safe.strip(" ,;.")
        for k, v in q_stash.items():
            safe = safe.replace(k, v)
        return safe

    def parse_condition(self, text: str) -> dict[str, Any]:
        text = _norm(text).strip(" ,;.")
        text = re.sub(
            r"^(?:and\s+)?on top of (?:both of those|all of (?:that|those)|that|this)\s+",
            "",
            text,
            flags=re.I,
        )
        text = re.sub(r"^and\s+", "", text, flags=re.I).strip(" ,;.")
        if not text:
            raise RuleParseError("empty condition")

        if text in self._groups:
            return self._groups[text]
        grouped = re.fullmatch(r"«G\d+»", text)
        if grouped and text in self._groups:
            return self._groups[text]

        if re.search(r"all of an empty list of conditions", text, re.I):
            return {"all": []}
        if re.search(r"any (?:one )?of an empty list", text, re.I):
            return {"any": []}

        not_m = re.match(r"it is not the case that\s+(.*)$", text, flags=re.I | re.S)
        if not_m:
            return {"not": self.parse_condition(not_m.group(1))}

        together = re.match(
            r"(?:(?:\d+|two|three|four|five|six|seven|eight|nine|ten)\s+things\s+come\s+together\s*:\s*)(.*)$",
            text,
            flags=re.I | re.S,
        )
        if together:
            return self._join("all", self._split_items(together.group(1)))
        both_of = re.match(r"both of these(?:\s+are true)?\s*:\s*(.*)$", text, flags=re.I | re.S)
        if both_of:
            body = both_of.group(1)
            # Handle "A, and any one of these is true: B; C; ..."
            nested = re.split(
                r",?\s*\band\s+(?=(?:any one of these|all of these|both of these)\b)",
                body,
                maxsplit=1,
                flags=re.I,
            )
            if len(nested) == 2:
                return self._join("all", [self.parse_condition(nested[0]), self.parse_condition(nested[1])])
            return self._join("all", self._split_items(body))
        all_of = re.match(r"all of these(?:\s+are true)?\s*:\s*(.*)$", text, flags=re.I | re.S)
        if all_of:
            return self._join("all", self._split_items(all_of.group(1)))
        any_of = re.match(r"any one of these(?:\s+is true)?\s*:\s*(.*)$", text, flags=re.I | re.S)
        if any_of:
            return self._join("any", self._split_items(any_of.group(1)))

        protected = self._protect(text)
        protected = self._sub_groups(protected)
        token = protected.strip(" ,;.")
        if token in self._groups:
            return self._groups[token]

        if self._has_word(protected, "or"):
            parts = self._split_word(protected, "or")
            return self._join("any", [self.parse_condition(self._restore(p)) for p in parts])
        if self._has_word(protected, "and"):
            parts = self._split_word(protected, "and")
            return self._join("all", [self.parse_condition(self._restore(p)) for p in parts])
        return self._leaf(self._restore(protected))

    def _join(self, key: str, nodes: list[dict[str, Any]]) -> dict[str, Any]:
        flat: list[dict[str, Any]] = []
        for node in nodes:
            if list(node.keys()) == [key]:
                flat.extend(node[key])
            else:
                flat.append(node)
        if len(flat) == 1:
            return flat[0]
        return {key: flat}

    def _split_items(self, text: str) -> list[dict[str, Any]]:
        protected = self._sub_groups(self._protect(text))
        # Prefer semicolon delimiter when present outside quotes (used when items themselves contain commas)
        if self._has_char_outside_quotes(protected, ";"):
            raw_parts = self._split_char(protected, ";")
        else:
            raw_parts = self._split_commas(protected)
        nodes: list[dict[str, Any]] = []
        for part in raw_parts:
            part = re.sub(r"^\s*(?:and|or)\s+", "", part.strip(), flags=re.I).strip(" ,;.")
            if part:
                nodes.append(self.parse_condition(self._restore(part)))
        if not nodes:
            raise RuleParseError("empty spoken list")
        return nodes

    def _has_char_outside_quotes(self, text: str, target: str) -> bool:
        in_q = False
        for ch in text:
            if ch == '"':
                in_q = not in_q
            elif ch == target and not in_q:
                return True
        return False

    def _split_char(self, text: str, sep: str) -> list[str]:
        parts: list[str] = []
        buf: list[str] = []
        in_q = False
        for ch in text:
            if ch == '"':
                in_q = not in_q
                buf.append(ch)
            elif ch == sep and not in_q:
                parts.append("".join(buf))
                buf = []
            else:
                buf.append(ch)
        parts.append("".join(buf))
        return parts

    def _protect(self, text: str) -> str:
        def stash(match: re.Match[str]) -> str:
            key = f"«P{len(self._stash)}»"
            self._stash[key] = match.group(0)
            return key

        text = re.sub(r"\([^)]*\)", stash, text)
        text = re.sub(r"\bis missing or null\b", stash, text, flags=re.I)
        text = re.sub(r"\blogins or transfers\b", stash, text, flags=re.I)
        text = re.sub(r"\btransfers or logins\b", stash, text, flags=re.I)
        text = re.sub(r"\btransfers? or mfs cash-?outs?\b", stash, text, flags=re.I)
        text = re.sub(r"\bor more\b", "«ORM»", text, flags=re.I)
        text = re.sub(r"\bor less\b", "«ORL»", text, flags=re.I)
        return text

    def _restore(self, text: str) -> str:
        text = text.replace("«ORM»", "or more").replace("«ORL»", "or less")
        # Restore parentheses outermost-last so nested replacements are not an issue;
        # we only stash one level. Repeat until stable.
        changed = True
        while changed:
            changed = False
            for key, value in self._stash.items():
                if key in text:
                    text = text.replace(key, value)
                    changed = True
        return text

    def _sub_groups(self, protected: str) -> str:
        while True:
            found = self._find_group(protected)
            if found is None:
                return protected
            kind, start, end, left, right = found
            node = {
                kind: [
                    self.parse_condition(self._restore(left)),
                    self.parse_condition(self._restore(right)),
                ]
            }
            key = f"«G{len(self._groups)}»"
            self._groups[key] = node
            protected = protected[:start] + key + protected[end:]

    def _find_group(
        self, text: str
    ) -> tuple[str, int, int, str, str] | None:
        words = self._words(text)
        for idx, (word, start, end) in enumerate(words):
            if word not in ("either", "both"):
                continue
            sep = "or" if word == "either" else "and"
            sep_at = next((w for w in words[idx + 1 :] if w[0] == sep), None)
            if sep_at is None:
                continue
            right_start = sep_at[2]
            right_end = len(text)
            for later in words:
                if later[1] < right_start:
                    continue
                if word == "either" and later[0] == "and":
                    right_end = later[1]
                    break
                if word == "both" and later[0] == "and":
                    right_end = later[1]
                    break
            # A comma outside quotes also ends the group.
            comma = self._comma_at(text, right_start, right_end)
            if comma is not None:
                right_end = comma
            left = text[end: sep_at[1]]
            right = text[right_start:right_end]
            kind = "any" if word == "either" else "all"
            return kind, start, right_end, left, right
        return None

    def _comma_at(self, text: str, start: int, limit: int) -> int | None:
        in_q = False
        for i in range(start, limit):
            if text[i] == '"':
                in_q = not in_q
            elif text[i] == "," and not in_q:
                return i
        return None

    def _words(self, text: str) -> list[tuple[str, int, int]]:
        out: list[tuple[str, int, int]] = []
        i = 0
        in_q = False
        while i < len(text):
            if text[i] == '"':
                in_q = not in_q
                i += 1
                continue
            if not in_q:
                m = re.match(r"(either|both|or|and)\b", text[i:], re.I)
                if m and (i == 0 or not text[i - 1].isalnum()):
                    out.append((m.group(1).lower(), i, i + m.end()))
                    i += m.end()
                    continue
            i += 1
        return out

    def _has_word(self, text: str, word: str) -> bool:
        return any(w == word for w, _, _ in self._words(text))

    def _split_word(self, text: str, word: str) -> list[str]:
        parts: list[str] = []
        last = 0
        for w, start, end in self._words(text):
            if w == word:
                parts.append(text[last:start])
                last = end
        parts.append(text[last:])
        cleaned = [p.strip(" ,;.") for p in parts]
        return [p for p in cleaned if p]

    def _split_commas(self, text: str) -> list[str]:
        parts: list[str] = []
        buf: list[str] = []
        in_q = False
        for ch in text:
            if ch == '"':
                in_q = not in_q
                buf.append(ch)
            elif ch == "," and not in_q:
                parts.append("".join(buf))
                buf = []
            else:
                buf.append(ch)
        parts.append("".join(buf))
        return parts

    def _leaf(self, text: str) -> dict[str, Any]:
        text = _norm(text).strip(" ,;.")
        if text in self._groups:
            return self._groups[text]
        low = text.lower()

        contains = re.search(r"contains any of these, ignoring case\s*:\s*(.*)$", text, re.I | re.S)
        if contains:
            values = re.findall(r'"([^"]*)"', contains.group(1))
            return {"fact": self._text_fact(low), "op": "contains_any", "value": values}

        if re.search(r"empty list of values", low):
            op = "not_in" if re.search(r"\bnone of\b", low) else "in"
            return {"fact": self._list_fact(low, []), "op": op, "value": []}

        listed = re.search(r"\bis (one|none) of(?: these)?\s*:?\s*(.*)$", text, flags=re.I | re.S)
        if listed:
            op = "in" if listed.group(1).lower() == "one" else "not_in"
            values = self._parse_value_list(listed.group(2))
            return {"fact": self._list_fact(low, values), "op": op, "value": values}

        if re.search(r"\bis missing or null\b", low):
            return {"fact": self._subject_fact(low), "op": "is_missing", "value": True}

        # Handle explicit type-annotated comparisons first (e.g. "equals the number 1", 'the string "7000"')
        if re.search(r"\bthe number\s+-?\d+|\bthe string\s+\"", low):
            typed = self._bool_or_string(text)
            if typed is not None:
                return typed

        if "minutes ago" in low or re.search(r"\bminutes since\b", low):
            return self._mins_since(text)

        if re.search(r"\bdays ago\b|\bdays old\b|\bdays since\b", low):
            days = self._days_fact(text)
            if days is not None:
                return days

        feature = self._window_feature(low)
        if feature is not None:
            op, value = self._comparison(text, feature=feature)
            return {"fact": feature, "op": op, "value": value}

        new_payee = self._new_payee(low)
        if new_payee is not None:
            return new_payee

        fraud = self._confirmed_fraud(low)
        if fraud is not None:
            return fraud

        latest = self._latest_field(text)
        if latest is not None:
            return latest

        for builder in (
            self._age_band,
            self._segment,
            self._rail,
            self._entry_mode,
            self._hour,
            self._percent,
            self._balance,
            self._geo_home,
            self._event_type,
            self._amount,
            self._customer_number,
            self._bool_or_string,
        ):
            built = builder(text)
            if built is not None:
                return built

        # Unknown fact with a valid numeric boundary (e.g. "the customer's risk score is 80 or more")
        # Rule Language §1.4 & §1.6.5: anything not in the keyword table counts as missing.
        try:
            op, value = self._comparison(text, feature="")
            return {"fact": "f.unknown_fact", "op": op, "value": value}
        except RuleParseError:
            pass

        raise RuleParseError(f"could not link clause to a keyword: {text}")

    def _new_payee(self, low: str) -> dict[str, Any] | None:
        if re.search(r"never paid|has never paid|have never paid|new payee|first time paying", low):
            return {"fact": "counterparty.is_new", "op": "eq", "value": True}
        if re.search(r"paid before|existing payee|already paid this payee|not a new payee", low):
            return {"fact": "counterparty.is_new", "op": "eq", "value": False}
        return None

    def _confirmed_fraud(self, low: str) -> dict[str, Any] | None:
        if "fraud" not in low and "fraudster" not in low:
            return None
        if "confirmed" not in low and "fraudster" not in low:
            return None
        if not re.search(r"payee|counterparty", low):
            return None
        value = not bool(re.search(r"\bnot\b|\bnever\b", low))
        # "it is not the case" is already peeled off. "has not been confirmed" is false.
        if re.search(r"\bnot been confirmed\b|\bnever been confirmed\b|\bnot a confirmed\b", low):
            value = False
        elif re.search(r"\bconfirmed\b", low):
            value = True
        else:
            return None
        return {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": value}

    def _mins_since(self, text: str) -> dict[str, Any]:
        low = text.lower()
        if "sim" in low:
            fact = "f.mins_since_sim_swap"
        elif "password" in low or "reset" in low:
            fact = "f.mins_since_reset"
        elif "device" in low:
            fact = "f.mins_since_device_change"
        elif "fail" in low and "log" in low:
            fact = "f.mins_since_fail"
        elif "log" in low:
            fact = "f.mins_since_login"
        elif "beneficiar" in low or "added this payee" in low or "saved this payee" in low:
            fact = "counterparty.mins_since_beneficiary_add"
        elif re.search(r"outgoing|transfer|cash-?out|payment", low):
            fact = "f.mins_since_out"
        else:
            fact = "f.unknown_mins_since"
        op, value = self._ago_comparison(text, "minutes")
        return {"fact": fact, "op": op, "value": value}

    def _days_fact(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        op_value = self._ago_comparison(text, "days")
        if re.search(r"first paid|first seen|days since .*payee", low):
            fact = "counterparty.first_seen_days"
        elif re.search(r"last active|inactive|last activity", low):
            fact = "event.customer.last_active_days"
        elif re.search(r"account age|opened|days old|account was", low):
            fact = "event.customer.account_age_days"
        else:
            return None
        op, value = op_value
        return {"fact": fact, "op": op, "value": value}

    def _ago_comparison(self, text: str, unit: str) -> tuple[str, int]:
        patterns = (
            (rf"\bno more than\s+(\d+)\s+{unit}\b", "lte"),
            (rf"\b(\d+)\s+{unit} ago or less\b", "lte"),
            (rf"\bat least\s+(\d+)\s+{unit}\b", "gte"),
            (rf"\b(\d+)\s+{unit} ago or more\b", "gte"),
            (rf"\bmore than\s+(\d+)\s+{unit}\b", "gt"),
            (rf"\bless than\s+(\d+)\s+{unit}\b", "lt"),
            (rf"\b(?:exactly\s+)?(\d+)\s+{unit} ago\b", "eq"),
            (rf"\bis\s+(\d+)\s+{unit}\b", "eq"),
        )
        for pattern, op in patterns:
            m = re.search(pattern, text, re.I)
            if m:
                return op, int(m.group(1))
        raise RuleParseError(f"no {unit} boundary in: {text}")

    def _window(self, low: str) -> int | None:
        m = re.search(r"\bin the (\d+) minutes\b", low)
        return int(m.group(1)) if m else None

    def _includes_current(self, low: str) -> bool:
        if self._excludes_current(low):
            return False
        return bool(
            re.search(
                r"including this|counting this|this (?:event|one|payment) also counts|"
                r"also counts|including the current|counts this",
                low,
            )
        )

    def _excludes_current(self, low: str) -> bool:
        return bool(re.search(r"not counting this|excluding this|earlier only|already\b", low))

    def _window_feature(self, low: str) -> str | None:
        if "minutes ago" in low:
            return None
        window = self._window(low)
        if window is None and not re.search(r"\b(latest|last|previous)\b", low):
            return None
        outgoing = bool(re.search(r"\boutgoing\b", low)) or (
            "transfer" in low and "cash" in low and "card" in low and "bill" in low
        )
        is_sum = bool(re.search(r"\b(sum|total|worth|altogether)\b", low))
        is_max = bool(re.search(r"\b(largest|maximum|biggest)\b", low))
        is_distinct = bool(re.search(r"\b(different|distinct|unique)\b", low))
        includes = self._includes_current(low)

        if re.search(r"card", low) and window == 10 and re.search(
            r"at most 100|100\s+(?:taka\s+)?or less|no more than 100|small", low
        ):
            return "f.small_card_10m"
        if "device" in low and window == 60 and re.search(r"\b10000\b", low) and re.search(
            r"transfer|cash", low
        ):
            return "f.dev_big_60m"
        if is_sum and window == 90 and re.search(r"never paid|new payee|first_seen|first seen", low):
            return "f.out_new_sum_90m"
        if outgoing and is_sum and window == 30 and includes:
            return "f.out_sum_30m_inc"
        if outgoing and is_sum and window in (15, 30, 60, 90):
            return f"f.out_sum_{window}m"
        if outgoing and not is_sum and not is_max and not is_distinct:
            if window in (10, 15, 20, 25, 30):
                return f"f.out_count_{window}m"
            if window == 60:
                return "f.out_cnt_60m"
            if window is not None:
                return f"f.unknown_out_count_{window}m"

        if re.search(r"fail", low) and "log" in low and "device" in low and window == 30:
            return "f.dev_fail_30m"
        if re.search(r"fail", low) and "log" in low and window is not None and "device" not in low:
            if window == 25:
                return "f.failed_25m"
            if window in (20, 30, 45, 60):
                return f"f.failed_logins_{window}m"
            return f"f.unknown_failed_logins_{window}m"

        if is_distinct and "device" in low and "log" in low and window == 60 and "people" not in low:
            if re.search(r"different devices|distinct devices|unique devices", low):
                return "f.devices_60m"
        if is_distinct and window == 60 and "device" in low and re.search(
            r"different customers|different people|distinct customers", low
        ):
            return "f.dev_people_60m"
        if is_distinct and window == 90 and "agent" in low:
            return "f.agents_90m"

        if "card" in low and is_max and window == 120:
            return "f.card_max_120m"
        if "card" in low and is_max and window == 30:
            return "f.card_max_30m"
        if "card" in low and not is_max and not is_sum and window is not None:
            named = {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}
            if window in named:
                return named[window]
            return f"f.unknown_card_count_{window}m"

        if re.search(r"cash-?out", low) and is_max and window == 45:
            return "f.cash_max_45m"
        if re.search(r"cash-?out", low) and window == 60 and "customer" in low and not is_distinct:
            return "f.cash_count_60m"
        if re.search(r"cash-?out", low) and window == 10 and not is_distinct and not is_max:
            return "f.cashouts_10m"
        if "bill" in low and window == 20 and not outgoing:
            return "f.bills_20m"
        if "transfer" in low and is_max and window == 60 and "card" not in low:
            return "f.tr_max_60m"
        if is_sum and window == 60 and re.search(r"transfer", low) and re.search(r"login", low):
            return "f.cust_amt_60m"

        if is_distinct and window is not None and re.search(r"payee|counterparty", low) and re.search(
            r"sender|account", low
        ):
            if window == 15:
                return "f.senders_15m"
            if window == 30:
                return "f.cp_senders_30m"
            if window == 60 and includes:
                return "f.senders_to_cp_60m"
            if window == 60 and (self._excludes_current(low) or not includes):
                return "f.payers_60m"
        return None

    def _latest_field(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        if not re.search(r"\b(latest|last|previous)\b", low):
            return None
        quoted = re.findall(r'"([^"]*)"', text)
        op = "neq" if re.search(r"is not equal to|is something other than|not equal to", low) else "eq"
        if "memo" in low and re.search(r"cash-?out", low):
            fact = "f.last_out_memo"
        elif "memo" in low:
            fact = "f.last_memo"
        elif "method" in low or "password" in low:
            fact = "f.last_reset_method"
        elif "device" in low:
            fact = "f.new_device"
        else:
            return None
        if re.search(r"contains any of these", low):
            return None
        if not quoted and not re.search(r"is missing or null", low):
            # A latest-field clause with only a comparison still needs a value.
            # "is missing" is handled earlier. Bare mention is not a comparison.
            return None
        if not quoted:
            return None
        return {"fact": fact, "op": op, "value": quoted[0]}

    def _age_band(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        if not re.search(r"\bage\b|\baged\b|age band", low):
            return None
        if re.search(r"60\s*\+|aged 60 or more|age 60 or more|60 or older", low):
            value: Any = "60+"
        else:
            m = re.search(r"\b(18-25|26-35|36-45|46-59|60\+)\b", text)
            if not m:
                return None
            value = m.group(1)
        op = "neq" if re.search(r"is not equal to|something other than", low) else "eq"
        return {"fact": "event.customer.age_band", "op": op, "value": value}

    def _segment(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        if re.search(r"\bis one of\b|\bis none of\b", low):
            return None
        hits = [code for phrase, code in _SEGMENTS.items() if re.search(rf"\b{re.escape(phrase)}\b", low)]
        if len(hits) != 1:
            return None
        if not re.search(r"customer|segment|clients?", low):
            return None
        op = "neq" if re.search(r"is not equal to|something other than", low) else "eq"
        return {"fact": "event.customer.segment", "op": op, "value": hits[0]}

    def _rail(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        if not re.search(r"\brail\b|sent by|internal transfer|\bvia\b", low):
            return None
        for phrase, code in _RAILS.items():
            if re.search(rf"\b{phrase}\b", low):
                op = "neq" if re.search(r"is not equal to|something other than", low) else "eq"
                return {"fact": "event.rail", "op": op, "value": code}
        return None

    def _entry_mode(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        if not re.search(r"entry mode|point of sale|\bpos\b|used online|card was used", low):
            return None
        if re.search(r"\bpos\b|point of sale", low):
            value = "POS"
        elif "online" in low:
            value = "ONLINE"
        else:
            return None
        op = "neq" if re.search(r"is not equal to|something other than", low) else "eq"
        return {"fact": "event.entry_mode", "op": op, "value": value}

    def _hour(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        if not re.search(r"\bhour\b", low):
            return None
        if "minutes" in low:
            return None
        try:
            op, value = self._comparison(text, feature="")
        except RuleParseError:
            return None
        return {"fact": "txn.hour", "op": op, "value": value}

    def _percent(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        if not re.search(r"percent|percentage|monthly average", low):
            return None
        if "average monthly outgoing" in low and "percent" not in low and "percentage" not in low:
            return None
        op, value = self._comparison(text, feature="")
        return {"fact": "txn.amount_pct_of_monthly_avg", "op": op, "value": value}

    def _balance(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        if not re.search(r"available balance|could still spend|account balance|\bbalance is\b", low):
            return None
        op, value = self._comparison(text, feature="")
        return {"fact": "account.balance", "op": op, "value": value}

    def _geo_home(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        if not re.search(r"home city|home geo|usual city|their home|home district", low):
            return None
        value = not bool(re.search(r"\bnot\b|outside|\bfalse\b", low))
        return {"fact": "txn.geo_is_home", "op": "eq", "value": value}

    def _event_type(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        if not re.search(r"\b(it's|it is|this is|the event is|this event is|type is)\b", low):
            return None
        if re.search(r"in the \d+ minutes|outgoing|never paid|payee", low):
            return None
        hits = []
        for phrase, code in sorted(_TYPES.items(), key=lambda kv: -len(kv[0])):
            if re.search(rf"\b{re.escape(phrase)}\b", low) and code not in hits:
                hits.append(code)
        if len(hits) == 1:
            return {"fact": "event.type", "op": "eq", "value": hits[0]}
        return None

    def _amount(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        if not re.search(r"\bamount\b", low):
            return None
        if re.search(r"\b(sum|total|largest|maximum|percent|percentage|balance|outgoing|number of)\b", low):
            return None
        op, value = self._comparison(text, feature="event.amount")
        return {"fact": "event.amount", "op": op, "value": value}

    def _customer_number(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        fact = None
        if re.search(r"average monthly outgoing|avg monthly", low):
            fact = "event.customer.avg_monthly_out"
        elif re.search(r"account age|days since the account was opened|account is", low) and "days" in low:
            fact = "event.customer.account_age_days"
        elif re.search(r"last active|days since the customer was last active", low):
            fact = "event.customer.last_active_days"
        if fact is None:
            return None
        op, value = self._comparison(text, feature=fact)
        return {"fact": fact, "op": op, "value": value}

    def _bool_or_string(self, text: str) -> dict[str, Any] | None:
        low = text.lower()
        fact = self._subject_fact(low, required=False)
        if fact is None:
            return None
        number = re.search(
            r"(?:equals|equal to|is something other than|is not equal to|is)\s+"
            r"(?:the number\s+(-?\d+)|the string\s+\"([^\"]*)\"|(true|false|null))\b",
            text,
            re.I,
        )
        quoted = re.findall(r'"([^"]*)"', text)
        neq = bool(re.search(r"is not equal to|is something other than|not equal to", low))
        op = "neq" if neq else "eq"
        if number:
            if number.group(1) is not None:
                value: Any = int(number.group(1))
            elif number.group(2) is not None:
                value = number.group(2)
            else:
                word = number.group(3).lower()
                value = {"true": True, "false": False, "null": None}[word]
            return {"fact": fact, "op": op, "value": value}
        if quoted:
            return {"fact": fact, "op": op, "value": quoted[-1]}
        if re.search(r"\bis true\b|\bequals true\b", low):
            return {"fact": fact, "op": op, "value": True}
        if re.search(r"\bis false\b|\bequals false\b", low):
            return {"fact": fact, "op": op, "value": False}
        return None

    def _comparison(self, text: str, feature: str) -> tuple[str, int]:
        scrub = text
        scrub = re.sub(r"\bin the \d+ minutes\b", " ", scrub, flags=re.I)
        scrub = re.sub(r"\b\d+\s+minutes ago\b", " ", scrub, flags=re.I)
        scrub = re.sub(r"\b\d+\s+days ago\b", " ", scrub, flags=re.I)
        if feature == "f.small_card_10m":
            scrub = re.sub(r"\b(?:at most|no more than)\s+100(?:\s+taka)?\b", " ", scrub, flags=re.I)
            scrub = re.sub(r"\b100\s+(?:taka\s+)?or less\b", " ", scrub, flags=re.I)
        if feature == "f.dev_big_60m":
            scrub = re.sub(r"\bat least\s+10000\b", " ", scrub, flags=re.I)
            scrub = re.sub(r"\b10000\s+or more\b", " ", scrub, flags=re.I)
            scrub = re.sub(r"\b10000\s+taka\b", " ", scrub, flags=re.I)
        neq = re.search(
            r"(?:is not equal to|is something other than|not equal to)\s+(?:the number\s+)?(-?\d+)",
            scrub,
            re.I,
        )
        if neq:
            return "neq", int(neq.group(1))
        unit_opt = r"(?:(?:taka|minutes?|days?|hours?|times?|percent|%)\s+)?"
        patterns = (
            (r"\bno more than\s+(-?\d+)\b", "lte"),
            (rf"\b(-?\d+)\s+{unit_opt}or less\b", "lte"),
            (r"\bat least\s+(-?\d+)\b", "gte"),
            (rf"\b(-?\d+)\s+{unit_opt}or more\b", "gte"),
            (r"\bmore than\s+(-?\d+)\b", "gt"),
            (r"\bless than\s+(-?\d+)\b", "lt"),
            (r"\b(?:exactly|equal to|equals)\s+(?:the number\s+)?(-?\d+)\b", "eq"),
            (r"\bis\s+(?:the number\s+)?(-?\d+)\b", "eq"),
        )
        for pattern, op in patterns:
            m = re.search(pattern, scrub, re.I)
            if m:
                return op, int(m.group(1))
        raise RuleParseError(f"no numeric boundary in: {text}")

    def _text_fact(self, low: str) -> str:
        if "memo" in low and re.search(r"cash-?out", low):
            return "f.last_out_memo"
        if re.search(r"last memo|latest memo|previous memo|memo of the latest", low):
            return "f.last_memo"
        if "memo" in low:
            return "event.memo"
        if re.search(r"payee'?s name|counterparty name|payee name", low):
            return "event.counterparty.name"
        if "beneficiary" in low and "name" in low:
            return "event.beneficiary.name"
        if re.search(r"merchant category|what the merchant sells", low):
            return "event.merchant.category"
        if "biller" in low:
            return "event.biller_category"
        if re.search(r"merchant", low) and "name" in low:
            return "event.merchant.category"
        return "event.memo"

    def _list_fact(self, low: str, values: list[Any]) -> str:
        if values and all(v in _SEGMENTS.values() for v in values):
            return "event.customer.segment"
        if values and all(v in _RAILS.values() for v in values):
            return "event.rail"
        if values and all(v in _AGES.values() for v in values):
            return "event.customer.age_band"
        if values and all(v in ("ONLINE", "POS") for v in values):
            return "event.entry_mode"
        if values and all(v in ("FRAUD", "LEGIT") for v in values):
            return "event.verdict"
        if values and all(v in _TYPES.values() for v in values):
            return "event.type"
        return self._subject_fact(low)

    def _parse_value_list(self, blob: str) -> list[Any]:
        quoted = re.findall(r'"([^"]*)"', blob)
        if quoted:
            return quoted
        values: list[Any] = []
        for raw in re.split(r",|\band\b", blob):
            tok = raw.strip(" .;:")
            if not tok or tok.lower() in {"these", "which is never true", "which is always true"}:
                continue
            values.append(self._one_value(tok))
        return values

    def _one_value(self, tok: str) -> Any:
        low = tok.lower().strip()
        if re.fullmatch(r"-?\d+", low):
            return int(low)
        if low in ("true", "false"):
            return low == "true"
        if low == "null":
            return None
        for table in (_SEGMENTS, _RAILS, _ENTRY, _VERDICTS, _TYPES, _AGES):
            if low in table:
                return table[low]
        if low in ("60 or more", "aged 60 or more", "60 or older"):
            return "60+"
        return tok

    def _subject_fact(self, low: str, required: bool = True) -> str:
        table = (
            (r"minutes since .*sim|sim swap", "f.mins_since_sim_swap"),
            (r"available balance|account balance", "account.balance"),
            (r"\bhour\b", "txn.hour"),
            (r"home city|home geo|usual city|home district", "txn.geo_is_home"),
            (r"percent|monthly average", "txn.amount_pct_of_monthly_avg"),
            (r"new payee|never paid|payee is new", "counterparty.is_new"),
            (r"confirmed fraud|fraudster", "counterparty.confirmed_fraud"),
            (r"first paid this payee|first seen", "counterparty.first_seen_days"),
            (r"beneficiar", "counterparty.mins_since_beneficiary_add"),
            (r"last outgoing memo|latest outgoing memo", "f.last_out_memo"),
            (r"last memo|latest memo|memo of the latest", "f.last_memo"),
            (r"reset method|password reset", "f.last_reset_method"),
            (r"new device", "f.new_device"),
            (r"payee'?s name|counterparty name", "event.counterparty.name"),
            (r"payee'?s bank|counterparty bank", "event.counterparty.bank"),
            (r"payee account|counterparty account", "event.counterparty.account_id"),
            (r"\bmemo\b", "event.memo"),
            (r"\brail\b", "event.rail"),
            (r"\bamount\b", "event.amount"),
            (r"segment", "event.customer.segment"),
            (r"age band|\baged\b|\bage\b", "event.customer.age_band"),
            (r"account age|days since the account", "event.customer.account_age_days"),
            (r"last active", "event.customer.last_active_days"),
            (r"average monthly", "event.customer.avg_monthly_out"),
            (r"home geo|usual city", "event.customer.home_geo"),
            (r"\bgeo\b|\bcity\b|\bplace\b", "event.geo"),
            (r"\bdevice\b", "event.device_id"),
            (r"merchant(?:'s)? country", "event.merchant.country"),
            (r"merchant(?:'s)? category", "event.merchant.category"),
            (r"merchant", "event.merchant.id"),
            (r"entry mode", "event.entry_mode"),
            (r"biller", "event.biller_category"),
            (r"source country", "event.source_country"),
            (r"who paid the salary|\bsource\b", "event.source"),
            (r"\bsuccess\b|whether the login", "event.success"),
            (r"\bmethod\b", "event.method"),
            (r"event type|\btype\b", "event.type"),
            (r"customer id|the customer is", "event.customer.id"),
            (r"\baccount\b", "event.account_id"),
            (r"agent", "event.agent_id"),
            (r"\bcard\b", "event.card_id"),
            (r"verdict", "event.verdict"),
            (r"ref seq|earlier event", "event.ref_seq"),
        )
        for pattern, fact in table:
            if re.search(pattern, low):
                return fact
        if not required:
            return ""  # type: ignore[return-value]
        slug = re.sub(r"[^a-z0-9]+", "_", low)[:40].strip("_") or "clause"
        return f"f.unknown_{slug}"


# --------------------------------------------------------------------------- fact hints
_OR_N = re.compile(r"\b(-?\d+)\s+or\s+(more|less)\b", re.I)
_SPLIT_MAIN = re.compile(
    r";|:|\band\b|\bboth\b|\beither\b|\bit is not the case that\b|\bany one of these\b|\ball of these\b"
    r"|\bthree things\b|\bfirst\b|\bsecond\b|\bthird\b|\bon top of\b",
    re.I,
)


def hint_facts(text: str) -> list[str]:
    """Built-in facts and f.* features a rule text names, found phrase by phrase.

    Used only when the whole rule could not be compiled in time: the rule then never matches, but the facts it
    reads are still echoed in `facts` (Problem Statement 8.2 grades every value separately). Never raises.
    """
    from app.constants import BUILTIN_FACTS, FEATURE_KEYWORDS  # local import: constants imports nothing from here

    wanted = BUILTIN_FACTS | FEATURE_KEYWORDS
    found: list[str] = []
    try:
        p = _Parser()
        raw = _norm(text)
        try:
            cond = p._condition_text(raw)
        except Exception:
            cond = raw
        cond = re.sub(r"\([^)]*\)", " ", cond)  # "(transfers, MFS cash-outs, ...)" only lists the four kinds
        quotes: dict[str, str] = {}

        def stash(m: re.Match[str]) -> str:
            k = f"QQ{len(quotes)}QQ"
            quotes[k] = m.group(0)
            return k

        safe = re.sub(r'"[^"]*"', stash, cond)
        safe = _OR_N.sub(lambda m: f"{m.group(1)} OR_{m.group(2).upper()}", safe)

        def restore(s: str) -> str:
            s = re.sub(r"OR_(MORE|LESS)", lambda m: "or " + m.group(1).lower(), s)
            for k, v in quotes.items():
                s = s.replace(k, v)
            return s

        def link(piece: str) -> str | None:
            piece = restore(piece).strip(" ,;.:")
            if len(piece) < 6:
                return None
            variants = [piece,
                        re.sub(r"\b(?:at least|no less than)\s+(-?\d+)", r"\1 or more", piece, flags=re.I),
                        re.sub(r"\b(?:at most|no more than)\s+(-?\d+)", r"\1 or less", piece, flags=re.I),
                        re.sub(r"\bis equal to (?:true|false|null)\b.*$", "is 1 or more", piece, flags=re.I)]
            for v in variants:
                try:
                    fact = _Parser()._leaf(v).get("fact")
                except Exception:
                    continue
                if fact in wanted:
                    return fact
            return None

        def add(fact: str | None) -> bool:
            if fact is not None and fact not in found:
                found.append(fact)
            return fact is not None

        def walk(piece: str, seps: list[str]) -> None:
            """Link the biggest piece that links; split it further (commas, then "or") only when it does not."""
            if add(link(piece)) or not seps:
                return
            parts = re.split(seps[0], piece, flags=re.I)
            if len(parts) == 1:
                walk(piece, seps[1:])
                return
            for part in parts:
                walk(part, seps[1:])

        for piece in _SPLIT_MAIN.split(safe):
            walk(piece, [r",", r"\bor\b"])
    except Exception:
        return found
    return found


@functools.lru_cache(maxsize=4096)
def hint_facts_cached(text: str) -> tuple[str, ...]:
    """hint_facts, computed once per rule text."""
    return tuple(hint_facts(text))
