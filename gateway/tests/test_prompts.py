import asyncio
import secrets

import pytest

from app.evals import grade
from app.main import app
from app.prompts import PromptVersion, render

from . import fake_provider

ADMIN = {"Authorization": "Bearer admin-test"}
V1 = [{"role": "user", "content": "Is this a refund request? {{text}}"}]
V2 = [
    {"role": "system", "content": "Answer yes or no."},
    {"role": "user", "content": "Refund request? {{text}}"},
]


class AdminTeam:
    def __init__(self, http, team_id: int, api_key: str):
        self.http, self.id, self.key = http, team_id, api_key

    async def admin(self, path: str, body: dict | None = None):
        url = f"/api/admin/teams/{self.id}/{path}"
        if body is None:
            return await self.http.get(url, headers=ADMIN)
        return await self.http.post(url, headers=ADMIN, json=body)

    async def ask(self, **body):
        headers = {"Authorization": f"Bearer {self.key}", "X-Tomato-Cache": "skip"}
        return await self.http.post(
            "/v1/chat/completions", headers=headers, json={"model": "auto", **body}
        )


@pytest.fixture
async def team(http) -> AdminTeam:
    body = {"name": f"team-{secrets.token_hex(4)}"}
    created = (await http.post("/api/admin/teams", headers=ADMIN, json=body)).json()
    team = AdminTeam(http, created["id"], created["api_key"])
    for messages in (V1, V2):
        await team.admin("prompts", {"name": "is-refund", "messages": messages})
    return team


def sent() -> list[dict]:
    return fake_provider.seen[-1]["messages"]


async def test_admin_api_needs_the_token(http):
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        assert (await http.get("/api/admin/teams", headers=headers)).status_code == 401


async def test_first_version_is_live_and_later_ones_wait(team):
    prompt = {"name": "is-refund", "variables": {"text": "money back"}}
    response = await team.ask(prompt=prompt)
    assert response.headers["x-tomato-prompt-version"] == "1"
    assert sent() == [{"role": "user", "content": "Is this a refund request? money back"}]


async def test_promote_and_roll_back_need_no_deploy(team):
    prompt = {"name": "is-refund", "variables": {"text": "x"}}
    for version in (2, 1):
        await team.ask(prompt=prompt)  # fills the prompt cache
        done = await team.admin("prompts/is-refund/promote", {"version": version})
        assert done.json()["live_version"] == version
        response = await team.ask(prompt=prompt)
        assert response.headers["x-tomato-prompt-version"] == str(version)
    assert (await team.admin("prompts/is-refund/promote", {"version": 9})).status_code == 404


async def test_caller_can_pick_a_version_and_add_messages(team):
    prompt = {"name": "is-refund", "version": 2, "variables": {"text": "call 9876543210"}}
    await team.ask(prompt=prompt, messages=[{"role": "user", "content": "Be quick."}])
    assert [m["content"] for m in sent()] == [
        "Answer yes or no.",
        "Refund request? call [PHONE]",  # variables are redacted too
        "Be quick.",
    ]


async def test_prompt_mistakes_are_clear(team, http, api_key):
    missing = await team.ask(prompt={"name": "is-refund"})
    assert missing.status_code == 400 and "text" in missing.json()["error"]["message"]
    assert (await team.ask(prompt={"name": "nope"})).status_code == 404
    assert (await team.ask(prompt="is-refund")).status_code == 400
    assert (await team.ask()).status_code == 400
    # Another team cannot use this team's prompt.
    headers = {"Authorization": f"Bearer {api_key}"}
    body = {"prompt": {"name": "is-refund", "variables": {"text": "x"}}}
    assert (await http.post("/v1/chat/completions", headers=headers, json=body)).status_code == 404


async def test_saving_at_the_same_time_gives_different_numbers(team):
    save = {"name": "busy", "messages": V1}
    replies = await asyncio.gather(*[team.admin("prompts", save) for _ in range(10)])
    assert sorted(r.json()["version"] for r in replies) == list(range(1, 11))


def test_a_value_with_braces_is_not_filled_in_again():
    prompt = PromptVersion("p", 1, [{"role": "user", "content": "{{a}} {{ b }}"}])
    assert render(prompt, {"a": "{{b}}", "b": 2})[0]["content"] == "{{b}} 2"


@pytest.mark.parametrize(
    "grader, output, expected, passed",
    [
        ("exact", " Yes.\n", "yes", True),
        ("exact", "yes, it is", "yes", False),
        ("contains", "Sure, Yes  it is", "yes it", True),
        ("json", '{"a": 1, "b": 2}', '{"b": 2, "a": 1}', True),
        ("json", "nope", "{}", False),
    ],
)
def test_graders(grader, output, expected, passed):
    assert grade(grader, output, expected) == passed


async def run_eval(team, **extra) -> dict:
    items = [
        {"variables": {"text": "money back"}, "expected": "yes"},
        {"variables": {"text": "nice food"}, "expected": "no"},
    ]
    await team.admin("datasets", {"name": "refunds", "items": items})
    body = {
        "prompt": "is-refund",
        "dataset": "refunds",
        "versions": [1, 2],
        "models": ["openai/gpt-oss-20b", "gemini-2.5-flash-lite"],
        **extra,
    }
    started = await team.admin("evals", body)
    assert started.status_code == 200, started.text
    await asyncio.gather(*app.state.evals.running)
    return (await team.admin(f"evals/{started.json()['id']}")).json()


async def test_two_versions_on_two_models(team):
    fake_provider.answers.update(
        {
            ("groq", "Is this a refund request? money back"): "Yes",
            ("groq", "Refund request? money back"): "Yes",
            ("groq", "Refund request? nice food"): "No.",
            ("gemini", "Refund request? nice food"): "no",
        }
    )
    run = await run_eval(team)
    assert run["status"] == "done"
    scores = {(s["version"], s["model"].split("-")[0]): s for s in run["summary"]}
    assert {k: s["accuracy"] for k, s in scores.items()} == {
        (1, "gemini"): 0,
        (1, "openai/gpt"): 0.5,
        (2, "gemini"): 0.5,
        (2, "openai/gpt"): 1,
    }
    assert all(s["cost_inr"] > 0 and s["p50_ms"] > 0 and s["errors"] == 0 for s in scores.values())


async def test_a_failing_model_gets_no_help_from_others(team):
    fake_provider.modes["gemini"] = "429"
    run = await run_eval(team)
    errors = {(s["version"], s["model"]): s["errors"] for s in run["summary"]}
    assert errors[(1, "gemini-2.5-flash-lite")] == 2
    assert errors[(1, "openai/gpt-oss-20b")] == 0
    assert run["status"] == "done"


async def test_eval_with_a_missing_variable_does_not_start(team):
    await team.admin(
        "prompts", {"name": "is-refund", "messages": [{"role": "user", "content": "{{x}}"}]}
    )
    await team.admin("datasets", {"name": "d", "items": [{"variables": {}, "expected": ""}]})
    body = {"prompt": "is-refund", "dataset": "d", "versions": [3], "models": ["gpt-6-luna"]}
    assert (await team.admin("evals", body)).status_code == 400
    assert not fake_provider.seen
