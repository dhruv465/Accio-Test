import secrets
import time
from collections import Counter

import pytest

from app.people import hide_people
from app.pii import redact_request

from . import fake_provider

ADMIN = {"Authorization": "Bearer admin-test"}


def hide(text: str) -> str:
    return hide_people(text, Counter())


@pytest.mark.parametrize(
    "text, expected",
    [
        ("My name is Asha Rao and my food is late", "My name is [NAME] and my food is late"),
        ("my name is asha rao, where is my order", "my name is [NAME], where is my order"),
        ("Hi, my name's Asha. Help!", "Hi, my name's [NAME]. Help!"),
        ("My name is Asha Rao wants a refund", "My name is [NAME] wants a refund"),
        ("Name: Dr. Asha Rao\nOrder: ORD-1001", "Name: [NAME]\nOrder: ORD-1001"),
        ('{"customer_name": "Asha Rao"}', '{"customer_name": "[NAME]"}'),
        ("naam: Ravi Kumar", "naam: [NAME]"),
        ("mera naam Rahul Verma hai", "mera naam [NAME] hai"),
        ("mera naam rahul hai", "mera naam [NAME] hai"),
        ("मेरा नाम प्रिया शर्मा है", "मेरा नाम [NAME] है"),
        (
            "Deliver to Flat 12B, Rose Apartments, MG Road, Bengaluru 560001. Thanks",
            "Deliver to [ADDRESS]. Thanks",
        ),
        ("I am at Flat No. 4, 2nd Floor, Opp. SBI, Pune please", "I am at [ADDRESS] please"),
        ("I live at 22 Park Street, Kolkata and it is late", "I live at [ADDRESS] and it is late"),
        ("Come to 22 Park Street, Kolkata", "Come to [ADDRESS]"),
        ("Address: H.No. 7/2, Gandhi Nagar, Jaipur - 302015", "Address: [ADDRESS]"),
        ('{"address": "12 MG Road, Pune"}', '{"address": "[ADDRESS]"}'),
        ("my address is flat 3, green park colony, [PHONE]", "my address is [ADDRESS], [PHONE]"),
        ("mera pata hai 14 Shastri Nagar, Delhi", "mera pata hai [ADDRESS]"),
        ("मेरा पता है मकान नंबर 5, गांधी नगर, दिल्ली", "मेरा पता है [ADDRESS]"),
        ("pin code 560 034", "pin code [ADDRESS]"),
        ("पिन कोड 560034 है", "पिन कोड [ADDRESS] है"),
    ],
)
def test_names_and_addresses_are_hidden(text, expected):
    assert hide(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "My name is not on the order",
        "my name is wrong on the bill",
        "mera naam galat hai",
        "What is your name?",
        "Dish Name: Paneer Tikka",
        '{"name": "Paneer Tikka"}',
        "I am hungry",
        "Flat 50% off, only today",
        "Flat 50, hurry",
        "Where is order 560034?",
        "Rs 560034",
        "2 biryani, 1 naan, 3 roti",
        "Order ORD-1001, 2 Plates Paneer Main course",
        "The address is wrong",
        "How do I change my address?",
        "Deliver it to my office",
        "deliver to me in 20 minutes",
        "What is the main road to success?",
        "Is there a house wine, or 2 beers?",
        "मेरा नाम गलत है",
        "मेरा ऑर्डर 560034 कहाँ है",
    ],
)
def test_other_text_is_kept(text):
    assert hide(text) == text


def test_only_when_the_team_asks():
    body = {
        "model": "auto",
        "messages": [{"role": "user", "content": "My name is Asha, 9876543210"}],
        "tools": [{"type": "function", "function": {"name": "get_order"}}],
    }
    assert redact_request(body)[1] == {"phone": 1}
    safe, counts = redact_request(body, people=True)
    assert safe["messages"][0]["content"] == "My name is [NAME], [PHONE]"
    assert safe["tools"] == body["tools"]
    assert counts == {"phone": 1, "name": 1}


@pytest.mark.parametrize("part", ["a", "A ", "flat 1, ", "my name is ", "1 A ", "address: ", "12 "])
def test_long_text_does_not_freeze_the_gateway(part):
    started = time.perf_counter()
    hide(part * 20_000)
    assert time.perf_counter() - started < 1


@pytest.mark.parametrize("setting, sent", [(True, "My name is [NAME]"), (False, "My name is Asha")])
async def test_team_setting(http, setting, sent):
    team = {"name": f"team-{secrets.token_hex(4)}", "hide_people": setting}
    key = (await http.post("/api/admin/teams", headers=ADMIN, json=team)).json()["api_key"]
    message = {"role": "user", "content": "My name is Asha"}
    await http.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}", "X-Tomato-Cache": "skip"},
        json={"model": "auto", "messages": [message]},
    )
    assert fake_provider.seen[-1]["messages"][0]["content"] == sent


async def test_team_setting_must_be_true_or_false(http):
    team = {"name": f"team-{secrets.token_hex(4)}", "hide_people": "yes"}
    assert (await http.post("/api/admin/teams", headers=ADMIN, json=team)).status_code == 400
