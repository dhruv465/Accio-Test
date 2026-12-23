"""Hides personal details in a request before anything else sees it.

Phone numbers, emails, Aadhaar and PAN become placeholders such as [PHONE]. The hard part is
order IDs: 9876543210 can be a phone number or an order. We keep a number when the words or
letters just before it say it is an ID, and hide it otherwise. Names and postal addresses are in people.py.
"""

import json
import re
from collections import Counter
from typing import Any

from .people import hide_people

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

# The first check stops the search from restarting at every letter, which froze on long words.
EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PAN = re.compile(r"(?<![A-Z0-9])[A-Z]{5}\d{4}[A-Z](?![A-Z0-9])", re.IGNORECASE)
AADHAAR = re.compile(r"(?<!\d)(?<!\d[ -])\d{4}([ -]?)\d{4}\1\d{4}(?!\d)(?![ -]\d{4})")
AADHAAR_LABEL = re.compile(r"(?:a+dh?a+r|uidai|आधार)[^\d]{0,30}$", re.IGNORECASE)
PHONE = re.compile(
    r"(?<!\d)(?<!\d\.)(\+?91[ -]?|0)?"
    r"(?:[6-9]\d{4}[ -]?\d{5}|[6-9]\d{2}[ -]\d{3}[ -]\d{4}|[6-9]\d{3}[ -]\d{3}[ -]\d{3})(?!\d)"
)

# Hindi digits become ASCII for matching. Each is one character, so positions stay the same.
HINDI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

# People also write a number as they say it: "nau aath saat", "नौ आठ सात", "double nine eight".
DIGIT_WORDS = {
    word: str(digit)
    for digit, spoken in enumerate(
        [
            "zero oh shunya sifar शून्य ज़ीरो जीरो",
            "one ek एक वन",
            "two do दो टू",
            "three teen tin तीन थ्री",
            "four char chaar चार फोर",
            "five paanch panch पाँच पांच फाइव",
            "six chhe chhah che cheh छह छः छ छे सिक्स",
            "seven saat sat सात सेवन",
            "eight aath ath आठ एट",
            "nine nau no नौ नाइन",
        ]
    )
    for word in spoken.split()
}
TIMES = {"double": 2, "triple": 3, "डबल": 2, "ट्रिपल": 3}
_WORD = "|".join(sorted([*DIGIT_WORDS, *TIMES, r"\d+"], key=len, reverse=True))
# Eight parts or more, so "do teen din" (two or three days) is never a number.
SPOKEN = re.compile(rf"(?<!\w)(?:{_WORD})(?:[\s,.-]+(?:{_WORD})){{7,}}(?!\w)", re.IGNORECASE)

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


def _spoken_digits(text: str) -> str:
    digits, times = "", 1
    for word in re.split(r"[\s,.-]+", text.lower()):
        if word in TIMES:
            times = TIMES[word]
        else:
            digits += DIGIT_WORDS.get(word, word) * times
            times = 1
    return digits


def _find(text: str, before: str) -> list[tuple[int, int, str]]:
    """Spans to hide. `before` is what comes before the text, such as the name of a JSON field."""
    text = text.translate(HINDI_DIGITS)
    found: list[tuple[int, int, str]] = []
    taken = bytearray(len(text))  # 1 where something is already found

    def add(match: re.Match, kind: str) -> None:
        start, end = match.span()
        if not any(taken[start:end]):
            taken[start:end] = b"\1" * (end - start)
            found.append((start, end, kind))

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
    for match in SPOKEN.finditer(text):
        digits = _spoken_digits(match[0])
        if match[0].replace(" ", "").isdigit() or _is_id(context(match)):
            continue
        if PHONE.fullmatch(digits):
            add(match, "phone")
        elif AADHAAR.fullmatch(digits) and (
            AADHAAR_LABEL.search(context(match)) or has_aadhaar_checksum(digits)
        ):
            add(match, "aadhaar")
    return sorted(found)


def redact(text: str, counts: Counter, before: str = "", people: bool = False) -> str:
    parts, last = [], 0
    for start, end, kind in _find(text, before):
        parts += [text[last:start], f"[{kind.upper()}]"]
        last = end
        counts[kind] += 1
    text = "".join(parts) + text[last:]
    # A label such as "address: " is never changed itself, so it can be cut off again.
    return hide_people(before + text, counts)[len(before) :] if people else text


def _walk(value: Any, counts: Counter, people: bool, key: str = "", numbers: bool = False) -> Any:
    if isinstance(value, str):
        if key == "arguments":  # a tool call's arguments are JSON inside a string
            try:
                arguments = json.loads(value)
            except ValueError:
                return redact(value, counts, people=people)
            before = counts.total()
            hidden = _walk(arguments, counts, people, numbers=True)
            return json.dumps(hidden, ensure_ascii=False) if counts.total() > before else value
        return value if value.startswith("data:") else redact(value, counts, f"{key}: ", people)
    if isinstance(value, list):
        return [_walk(v, counts, people, key, numbers) for v in value]
    if isinstance(value, dict):
        # Inside a tool's arguments, "id" and "url" are ordinary text.
        return {
            k: v if k in SKIPPED_KEYS and not numbers else _walk(v, counts, people, k, numbers)
            for k, v in value.items()
        }
    if numbers and type(value) is int:
        hidden = redact(str(value), counts, f"{key}: ")
        return value if hidden == str(value) else hidden
    return value


def redact_request(body: dict, people: bool = False) -> tuple[dict, dict[str, int]]:
    """Return a safe copy of the request, and how many of each kind were hidden.

    `people` also hides names and postal addresses.
    """
    counts: Counter = Counter()
    return _walk(body, counts, people), dict(counts)
