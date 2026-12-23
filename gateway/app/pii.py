"""Hides personal details in a request before anything else sees it.

Phone numbers, emails, Aadhaar and PAN become placeholders such as [PHONE]. The hard part is
order IDs: 9876543210 can be a phone number or an order. We keep a number when the words or
letters just before it say it is an ID, and hide it otherwise.
"""

import json
import re
from collections import Counter
from typing import Any

SEP = r"[\s:#=_\"'-]*"
# "order 98...", "Order ID: 98...", "invoice no. is 98...", "ऑर्डर 98..."
ID_LABEL = re.compile(
    r"(?:(?<![a-z])(?:order|invoice|transaction|txn|utr|awb|tracking|ticket)|ऑर्डर|आर्डर)"
    + SEP
    + r"(?:(?:id|number|num|no\.?|is|आईडी|नंबर)"
    + SEP
    + r"){0,3}$",
    re.IGNORECASE,
)
# Capital letters stuck to the number, as in ORD-9876543210
ID_PREFIX = re.compile(r"(?<![A-Za-z])([A-Z]+)[-_]?$")
PHONE_WORDS = {"PH", "PHONE", "MOB", "MOBILE", "TEL", "CALL", "CONTACT", "WHATSAPP", "NO"}

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PAN = re.compile(r"(?<![A-Z0-9])[A-Z]{5}\d{4}[A-Z](?![A-Z0-9])", re.IGNORECASE)
AADHAAR = re.compile(r"(?<!\d)(?<!\d[ -])\d{4}([ -]?)\d{4}\1\d{4}(?!\d)(?![ -]\d{4})")
AADHAAR_LABEL = re.compile(r"(?:a+dh?a+r|uidai|आधार)[^\d]{0,30}$", re.IGNORECASE)
PHONE = re.compile(
    r"(?<!\d)(?<!\d\.)(\+?91[ -]?|0)?"
    r"(?:[6-9]\d{4}[ -]?\d{5}|[6-9]\d{2}[ -]\d{3}[ -]\d{4}|[6-9]\d{3}[ -]\d{3}[ -]\d{3})(?!\d)"
)

# Hindi digits become ASCII for matching. Each is one character, so positions stay the same.
HINDI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

# Values under these keys are links or file data, not text.
SKIPPED_KEYS = {"id", "tool_call_id", "url", "data", "file_data"}

VERHOEFF_D = [
    [(j + i) % 5 for j in range(5)] + [(j + i) % 5 + 5 for j in range(5)] for i in range(5)
]
VERHOEFF_D += [
    [(i - j) % 5 + 5 for j in range(5)] + [(i - j) % 5 for j in range(5)] for i in range(5)
]
VERHOEFF_P = [list(range(10)), [1, 5, 7, 6, 2, 8, 3, 0, 9, 4]]
for _ in range(6):
    VERHOEFF_P.append([VERHOEFF_P[-1][n] for n in VERHOEFF_P[1]])


def has_aadhaar_checksum(digits: str) -> bool:
    """The last digit of a real Aadhaar number is a Verhoeff checksum of the others."""
    check = 0
    for i, digit in enumerate(reversed(digits)):
        check = VERHOEFF_D[check][VERHOEFF_P[i % 8][int(digit)]]
    return check == 0


def _is_id(before: str) -> bool:
    if ID_LABEL.search(before):
        return True
    prefix = ID_PREFIX.search(before)
    return bool(prefix) and prefix[1] not in PHONE_WORDS


def _find(text: str, before: str) -> list[tuple[int, int, str]]:
    """Spans to hide. `before` is what comes before the text, such as the name of a JSON field."""
    text = text.translate(HINDI_DIGITS)
    found: list[tuple[int, int, str]] = []

    def add(match: re.Match, kind: str) -> None:
        if all(match.end() <= start or match.start() >= end for start, end, _ in found):
            found.append((*match.span(), kind))

    def context(match: re.Match) -> str:
        start = match.start()
        return (before if start < 60 else "") + text[max(0, start - 60) : start]

    for match in EMAIL.finditer(text):
        add(match, "email")
    for match in PAN.finditer(text):
        if not _is_id(context(match)):
            add(match, "pan")
    for match in AADHAAR.finditer(text):
        # A bare 12-digit number is common, so ask for a sign that it is Aadhaar.
        said = AADHAAR_LABEL.search(context(match))
        likely = match[1] or has_aadhaar_checksum(re.sub(r"\D", "", match[0]))
        if said or (likely and not _is_id(context(match))):
            add(match, "aadhaar")
    for match in PHONE.finditer(text):
        if (match[1] or "").startswith("+") or not _is_id(context(match)):
            add(match, "phone")
    return sorted(found)


def redact(text: str, counts: Counter, before: str = "") -> str:
    parts, last = [], 0
    for start, end, kind in _find(text, before):
        parts += [text[last:start], f"[{kind.upper()}]"]
        last = end
        counts[kind] += 1
    return "".join(parts) + text[last:]


def _walk(value: Any, counts: Counter, key: str = "", numbers: bool = False) -> Any:
    if isinstance(value, str):
        if key == "arguments":  # a tool call's arguments are JSON inside a string
            try:
                arguments = json.loads(value)
            except ValueError:
                return redact(value, counts)
            before = counts.total()
            hidden = _walk(arguments, counts, numbers=True)
            return json.dumps(hidden, ensure_ascii=False) if counts.total() > before else value
        return value if value.startswith("data:") else redact(value, counts, f"{key}: ")
    if isinstance(value, list):
        return [_walk(v, counts, key, numbers) for v in value]
    if isinstance(value, dict):
        # Inside a tool's arguments, "id" and "url" are ordinary text.
        return {
            k: v if k in SKIPPED_KEYS and not numbers else _walk(v, counts, k, numbers)
            for k, v in value.items()
        }
    if numbers and type(value) is int:
        hidden = redact(str(value), counts, f"{key}: ")
        return value if hidden == str(value) else hidden
    return value


def redact_request(body: dict) -> tuple[dict, dict[str, int]]:
    """Return a safe copy of the request, and how many of each kind were hidden."""
    counts: Counter = Counter()
    return _walk(body, counts), dict(counts)
