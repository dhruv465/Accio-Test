"""Hides names and postal addresses, for teams that switch this on.

There is no pattern for a name, the way there is for a phone number. So we hide only what the words
around it give away: "my name is Asha", "Address: Flat 12, MG Road". A name on its own is missed.
A model would find more, but it would slow every request.

It is off unless a team asks for it. A chat app often needs the name: "what did I say my name was?"
"""

import re
from collections import Counter

# Combining marks are part of Hindi letters, but \w leaves them out.
LETTERS = r"[^\W\d_](?:[^\W\d_]|[\u0900-\u0963'’-])*"

NAME_LABEL = re.compile(
    r"""(?:\b(?:my|his|her|their)\s+(?:full\s+|first\s+|last\s+)?name(?:\s+is|['’]s|\s*:)
        | \b(?:customer|account\s+holder|receiver|recipient|passenger|patient|full|first|last)
          [\s_]?name(?:\s+is\b|["']?\s*[:=])
        | (?:^|[\n,;:])\s*(?-i:Name)\s*[:=]     # but not "Dish Name:", and not a field "name"
        | \b(?:mera|meri|mere|hamara|uska|unka)\s+(?:naam|nam)\b | \bnaam\s*:
        | (?:मेरा|मेरी|हमारा|उसका|उनका)\s+(?:पूरा\s+)?नाम
        ) [\s"'*:]* """,
    re.IGNORECASE | re.VERBOSE,
)
NAME = re.compile(
    rf"(?:(?:mr|mrs|ms|dr|shri|smt)\.?\s+)?({LETTERS})((?:[ ]+{LETTERS}){{0,2}})", re.IGNORECASE
)
NOT_NAMES = re.compile(
    r"(?:"
    r"a|an|and|any|at|but|by|can|cancel|change|changed|could|for|from|has|have|hello|help|hi|"
    r"how|i|in|is|it|its|missing|my|no|not|nothing|of|ok|on|or|order|please|refund|same|should|"
    r"so|spelled|spelt|that|the|there|this|to|too|unknown|want|was|were|what|when|where|which|"
    r"who|why|will|with|would|wrong|yes|you|your|number|phone|email|address|aur|bhi|galat|hai|"
    r"he|hain|hoon|hun|ka|kaise|ke|ki|ko|kya|main|me|mein|mera|meri|nahi|nahin|par|se|और|का|की|"
    r"के|को|क्या|गलत|में|मेरा|मेरी|नहीं|पर|से|है|हैं|हूँ|हूं"
    r")",
    re.IGNORECASE,
)

PIN_CODE = re.compile(
    r"((?:\bpin\s*-?\s*code|\bpin|\bpostal\s+code|\bzip(?:\s*code)?|पिन\s*कोड|पिन)"
    r"(?:\s+is|\s+है)?[\s:=\"'#-]*)([1-9]\d{2}\s?\d{3})(?!\d)",
    re.IGNORECASE,
)
# Where an address can start: a label, "deliver to", or the number of a home, street or plot.
ADDRESS_LABEL = re.compile(
    r"""(?:\baddress(?:\s+is|["']?\s*[:=]) | \b(?:i\s+live|i\s+stay|deliver(?:\s+it)?)\s+(?:at|to|in)\b
        | \bpata\s+(?:hai|:) | (?:पता|एड्रेस)\s*(?:है|:) ) [\s"'*:]* """,
    re.IGNORECASE | re.VERBOSE,
)
HOME = r"(?:flat|house|h\.?\s?no|plot|door|villa|apartment|apt|room|shop|मकान|फ्लैट|घर|प्लॉट)"
HOME_NUMBER = re.compile(
    rf"(?<!\w){HOME}[\s.]*(?:(?:no|number|नंबर)\b[\s.]*)?[:#]?\s*[A-Z]?[ /-]?\d+(?:[/-]?\w+)?\s*,",
    re.IGNORECASE,
)
PLACE = (
    "road|rd|street|st|lane|gali|marg|nagar|colony|sector|block|phase|layout|cross|main|society|"
    "residency|apartments?|towers?|floor|vihar|enclave|chowk|puram|bagh|bazaar|circle|extension|"
    "रोड|सड़क|गली|मार्ग|नगर|कॉलोनी|सेक्टर|ब्लॉक|विहार|चौक|मंज़िल|मंजिल"
)
# Fewer words than above: "2 Plates Paneer Main course" is no address.
STREET = re.compile(
    r"(?<![\w.])\d+[A-Z]?(?:/\d+)?,?(?: [A-Z][\w.]*){1,3},? "
    r"(?:Road|Rd|Street|Lane|Marg|Nagar|Colony|Layout|Vihar|Enclave|Chowk)\b"
)
HAS_PLACE = re.compile(rf"(?<!\w)(?:{PLACE})(?!\w)", re.IGNORECASE)
SHORT_FORMS = re.compile(r"\b(?:opp|nr|st|rd|no|dr|apt|h)\.", re.IGNORECASE)
# An address ends with the sentence, or where an ordinary word shows that the talk goes on.
ADDRESS_END = re.compile(
    r"""[.?!।\n"\[\]{}<>] | [\s,]+(?:and|but|so|please|my|i|is|was|because|when|where|why|order|phone|
        email|call|aur|hai|hain|par|pe|mein|mera|meri|और|है|हैं|पर|में|मेरा|मेरी)(?!\w)""",
    re.IGNORECASE | re.VERBOSE,
)
MAX_ADDRESS = 200


def _name_end(text: str, start: int) -> int | None:
    match = NAME.match(text, start)
    if not match or NOT_NAMES.fullmatch(match[1]):
        return None
    end = match.end(1)
    capital = match[1][0].isupper()
    for word in re.finditer(r"\S+", match[2]):
        # "Asha Rao wants" stops at "wants", and "asha rao and" stops at "and".
        if NOT_NAMES.fullmatch(word[0]) or (capital and not word[0][0].isupper()):
            break
        end = match.start(2) + word.end()
    return end


def _address_end(text: str, start: int, sure: bool) -> int | None:
    """`sure` means the start alone shows a home. Otherwise the text must also name a place."""
    part = SHORT_FORMS.sub(lambda m: m[0][:-1] + "_", text[start : start + MAX_ADDRESS])
    stop = ADDRESS_END.search(part)
    part = part[: stop.start()] if stop else part
    part = part.rstrip(" ,;:'*-")
    has_pin = re.search(r"(?<!\d)[1-9]\d{2} ?\d{3}$", part)
    if not part or not (has_pin or HAS_PLACE.search(part) or (sure and part.count(",") >= 2)):
        return None
    return start + len(part)


def hide_people(text: str, counts: Counter) -> str:
    def replace(starts: re.Pattern, find_end, kind: str, keep_label: bool) -> None:
        nonlocal text
        parts, last = [], 0
        for match in starts.finditer(text):
            start = match.end() if keep_label else match.start()
            end = find_end(text, start) if match.start() >= last else None
            if end:
                parts += [text[last:start], f"[{kind}]"]
                last = end
                counts[kind.lower()] += 1
        text = "".join(parts) + text[last:]

    replace(NAME_LABEL, _name_end, "NAME", True)
    replace(ADDRESS_LABEL, lambda t, s: _address_end(t, s, False), "ADDRESS", True)
    replace(HOME_NUMBER, lambda t, s: _address_end(t, s, True), "ADDRESS", False)
    replace(STREET, lambda t, s: _address_end(t, s, True), "ADDRESS", False)
    text, pins = PIN_CODE.subn(r"\1[ADDRESS]", text)
    if pins:
        counts["address"] += pins
    return text
