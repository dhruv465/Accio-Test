import json
import time
from collections import Counter

import pytest

from app.pii import has_aadhaar_checksum, redact, redact_request


def hide(text: str) -> str:
    return redact(text, Counter())


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Call me on 9876543210", "Call me on [PHONE]"),
        ("+91 98765 43210 please", "[PHONE] please"),
        ("+91-9876543210", "[PHONE]"),
        ("09876543210", "[PHONE]"),
        ("987-654-3210", "[PHONE]"),
        ("ph9876543210", "ph[PHONE]"),
        ("MOB-9876543210", "MOB-[PHONE]"),
        ("मेरा नंबर ९८७६५४३२१० है", "मेरा नंबर [PHONE] है"),
        ("Cancel my order. 9876543210 is my number", "Cancel my order. [PHONE] is my number"),
        ("write to asha.k+food@mail.example.co.in.", "write to [EMAIL]."),
        ("Aadhaar 1234 5678 9012", "Aadhaar [AADHAAR]"),
        ("my aadhar number is 123456789012", "my aadhar number is [AADHAAR]"),
        ("2345-6789-0123", "[AADHAAR]"),
        ("234123412346", "[AADHAAR]"),  # bare, but the checksum is right
        ("आधार २३४५ ६७८९ ०१२३", "आधार [AADHAAR]"),
        ("PAN ABCDE1234F", "PAN [PAN]"),
        ("pan is abcpk1234f, ok", "pan is [PAN], ok"),
        ("9876543210, a@b.in", "[PHONE], [EMAIL]"),
        ("मेरा नंबर नौ आठ सात छह पाँच चार तीन दो एक शून्य है", "मेरा नंबर [PHONE] है"),
        ("नौ, आठ, सात, छः, पांच, चार, तीन, दो, एक, शून्य।", "[PHONE]।"),
        ("mera number nau aath 7 6 5 char teen do ek zero hai", "mera number [PHONE] hai"),
        ("nine eight double seven six five four three two one", "[PHONE]"),
        ("मेरा आधार दो तीन चार पाँच छह सात आठ नौ एक दो तीन चार है", "मेरा आधार [AADHAAR] है"),
    ],
)
def test_personal_details_are_hidden(text, expected):
    assert hide(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Where is order 9876543210?",
        "Order ID: 9876543210",
        "order no. 9876543210",
        "My order number is 9876543210",
        '{"order_id": 9876543210}',
        "ORD-9876543210",
        "ORD9876543210",
        "#ORD_9876543210 is late",
        "मेरा ऑर्डर 9876543210 कहाँ है",
        "order 234123412346",
        "invoice ABCDE1234F",
        "Ref 234123412345",  # 12 digits, but the checksum is wrong
        "4111 1111 1111 1111",
        "1712345678",  # a timestamp
        "987654321",
        "98765432101",
        "Rs 7000 for 2 plates",
        "0.9876543210",
        "ऑर्डर नंबर नौ आठ सात छह पाँच चार तीन दो एक शून्य",
        "आर्डर आईडी ९८७६५४३२१० कहाँ है",
        "do teen din mein milega, ek do teen char",
        "one two three four five six seven eight nine ten",
    ],
)
def test_other_numbers_are_kept(text):
    assert hide(text) == text


def test_aadhaar_checksum_catches_any_single_wrong_digit():
    good = "234123412346"
    assert has_aadhaar_checksum(good)
    for i, digit in enumerate(good):
        for other in set("0123456789") - {digit}:
            assert not has_aadhaar_checksum(good[:i] + other + good[i + 1 :])


def test_every_part_of_a_request_is_covered():
    arguments = {"phone": 9876543210, "order_id": 9876543210, "id": "9876543211"}
    call = {"id": "call_9876543210", "function": {"name": "f", "arguments": json.dumps(arguments)}}
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,9876543210"}}
    body = {
        "model": "auto",
        "seed": 9876543210,
        "user": "a@b.in",
        "messages": [
            {"role": "system", "content": "Boss: 9876543210"},
            {"role": "user", "content": [{"type": "text", "text": "I am 9876543210"}, image]},
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "call_9876543210", "content": "email a@b.in"},
        ],
    }
    safe, counts = redact_request(body)
    messages = safe["messages"]
    assert counts == {"email": 2, "phone": 4}
    assert safe["seed"] == 9876543210 and safe["user"] == "[EMAIL]"
    assert messages[0]["content"] == "Boss: [PHONE]"
    assert messages[1]["content"] == [{"type": "text", "text": "I am [PHONE]"}, image]
    assert json.loads(messages[2]["tool_calls"][0]["function"]["arguments"]) == {
        "phone": "[PHONE]",
        "order_id": 9876543210,
        "id": "[PHONE]",
    }
    assert messages[2]["tool_calls"][0]["id"] == messages[3]["tool_call_id"] == "call_9876543210"
    assert body["user"] == "a@b.in"  # the original is not changed


@pytest.mark.parametrize("part", ["a", "9", "ek-", "a.", "nau ", "9876543210 "])
def test_long_text_does_not_freeze_the_gateway(part):
    started = time.perf_counter()
    hide(part * 20_000)
    assert time.perf_counter() - started < 1
