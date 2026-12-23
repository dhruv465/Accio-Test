import pytest

from app.cache import same_meaning
from app.main import app

from . import fake_provider

Q = "What is the capital of France?"
SAME = "Tell me the capital of France"


@pytest.fixture
def new_team(http):
    async def create(**settings):
        key = (await http.post("/api/eval/team", json=settings)).json()["api_key"]

        async def ask(question=Q, headers=None, **extra):
            message = {"role": "user", "content": question}
            response = await http.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}", **(headers or {})},
                json={"model": "auto", "messages": [message], **extra},
            )
            await app.state.cache.drain()
            return response

        return ask

    return create


def state(response) -> str:
    assert response.status_code == 200, response.text
    return response.headers["x-tomato-cache"]


async def test_same_question_in_other_words_is_a_hit(new_team):
    ask = await new_team()
    first, second = await ask(), await ask(SAME)
    assert (state(first), state(second)) == ("miss", "hit")
    text = [r.json()["choices"][0]["message"]["content"] for r in (first, second)]
    assert text[0] == text[1]
    assert second.json()["usage"]["total_tokens"] == 0
    assert float(second.headers["x-tomato-cache-similarity"]) > 0.88
    assert len(fake_provider.seen) == 1


async def test_streams_fill_and_use_the_cache(new_team):
    ask = await new_team()
    assert state(await ask(stream=True)) == "miss"
    hit = await ask(stream=True)
    assert state(hit) == "hit"
    assert "hi from groq" in hit.text and hit.text.endswith("data: [DONE]\n\n")
    assert state(await ask()) == "hit"


async def test_teams_never_share_answers(new_team):
    first, second = await new_team(), await new_team()
    await first()
    assert state(await second()) == "miss"


async def test_a_different_context_is_a_miss(new_team):
    ask = await new_team()
    await ask()
    assert state(await ask(temperature=0.1)) == "miss"
    assert state(await ask(model="gpt-6-luna")) == "miss"
    system = {"role": "system", "content": "Answer in Hindi."}
    question = {"role": "user", "content": Q}
    assert state(await ask(messages=[system, question])) == "miss"


async def test_threshold_and_ttl_belong_to_the_team(new_team):
    strict, off = await new_team(cache_threshold=1), await new_team(cache_ttl_seconds=0)
    await strict()
    assert state(await strict(SAME)) == "miss"
    await off()
    assert state(await off()) == "skip"


async def test_expired_answers_are_not_used(new_team):
    ask = await new_team()
    await ask()
    await app.state.teams.pool.execute(
        "UPDATE cache_entries SET created_at = created_at - interval '2 hours'"
    )
    assert state(await ask()) == "miss"


async def test_requests_that_must_not_be_cached(new_team):
    ask = await new_team()
    tools = [{"type": "function", "function": {"name": "get_order"}}]
    chaos = {"X-Tomato-Chaos": "fail-provider=groq"}
    for extra in (
        {"tools": tools},
        {"headers": chaos},
        {"headers": {"X-Tomato-Cache": "skip"}},
        {"question": "Is 9876543210 a good number?"},
        {"question": "word " * 200},
    ):
        assert [state(await ask(**extra)) for _ in range(2)] == ["skip", "skip"]


async def test_a_broken_stream_is_not_stored(new_team):
    ask = await new_team()
    fake_provider.modes["groq"] = "break-midway"
    await ask(stream=True)
    fake_provider.modes.clear()
    assert state(await ask(stream=True)) == "miss"


@pytest.mark.parametrize(
    "a, b",
    [
        ("What is your refund policy?", "Tell me about the refund policy"),
        ("How do I cancel my order?", "What are the steps to cancel an order?"),
        ("best biryani in Pune", "Best biryani in pune?"),
        ("Why can't I log in?", "Why can I not log in?"),
        ("What is the delivery fee?", "What are the delivery charges?"),
        ("Explain how photosynthesis works", "Describe how photosynthesis works"),
        ("How do I get a refund?", "What is the process for getting a refund?"),
    ],
)
def test_same_meaning(a, b):
    assert same_meaning(a, b) and same_meaning(b, a)


# All of these score above 0.8 on similarity alone, and most score above 0.9.
@pytest.mark.parametrize(
    "a, b",
    [
        ("Where is order 1234?", "Where is order 1235?"),
        ("Can I get a refund?", "Can I not get a refund?"),
        ("Can I get a refund?", "Can't I get a refund?"),
        ("Is the restaurant open today?", "Is the restaurant closed today?"),
        ("Convert Celsius to Fahrenheit", "Convert Fahrenheit to Celsius"),
        ("Is the driver allowed to call me?", "Am I allowed to call the driver?"),
        ("What is the policy before pickup?", "What is the policy after pickup?"),
        ("Best biryani in Pune", "Best biryani in Mumbai"),
        ("How do I turn on notifications?", "How do I turn off notifications?"),
        ("Does it contain nuts?", "Does it contain no nuts?"),
        ("best biryani in pune", "best biryani in mumbai"),
        (
            "write a story about an apple and a river and a ladder and a saddle and a window",
            "write a story about a candle and a river and a ladder and a saddle and a window",
        ),
        (
            "my order came late and the box was open, can i get my money back for the chicken",
            "my order came late and the box was open, can i get my money back for the paneer",
        ),
    ],
)
async def test_close_questions_with_other_answers_are_misses(new_team, a, b):
    ask = await new_team(cache_threshold=0.5)
    await ask(a)
    assert state(await ask(b)) == "miss"
