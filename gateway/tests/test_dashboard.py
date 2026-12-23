from datetime import UTC, datetime

from app.main import app

from . import fake_provider
from .test_prompts import ADMIN, AdminTeam, team  # noqa: F401
from .test_traces import redis, saved  # noqa: F401

VIEWER = {"Authorization": "Bearer viewer-test"}


async def test_viewer_can_look_but_not_change(http):
    assert (await http.get("/api/admin/me", headers=VIEWER)).json()["can_edit"] is False
    assert (await http.get("/api/admin/metrics", headers=VIEWER)).status_code == 200
    created = await http.post("/api/admin/teams", headers=VIEWER, json={"name": "x"})
    assert created.status_code == 403
    assert (await http.get("/api/admin/metrics")).status_code == 401
    assert (await http.get("/api/admin/traces")).status_code == 401


async def test_metrics_tell_failures_from_refusals(http, redis, team: AdminTeam):  # noqa: F811
    async def numbers() -> dict:
        data = (await http.get("/api/admin/metrics?hours=1", headers=ADMIN)).json()
        assert len(data["steps"]) == 24
        assert sum(s["requests"] for s in data["steps"]) == data["total"]["requests"]
        return data

    hello = [{"role": "user", "content": "hello"}]
    # Traces from earlier tests may still be waiting. Once this one is saved, so are they.
    first = await team.ask(messages=hello)
    await saved(redis, first.headers["x-request-id"])
    before = (await numbers())["total"]
    await team.ask(messages=hello)
    wrong = {"type": "json_schema", "json_schema": {"name": "x", "schema": {"$ref": "nope:x"}}}
    fake_provider.replies[:] = ["{}"]
    await team.ask(messages=hello, response_format=wrong)  # a mistake by the caller
    fake_provider.modes.update(gemini="500", openai="500", groq="500")
    last = await team.ask(messages=hello)
    await saved(redis, last.headers["x-request-id"])

    data = await numbers()
    change = {k: data["total"][k] - before[k] for k in ("requests", "refused", "failed")}
    assert change == {"requests": 3, "refused": 1, "failed": 1}
    name = await app.state.teams.pool.fetchval("SELECT name FROM teams WHERE id = $1", team.id)
    row = next(t for t in data["teams"] if t["name"] == name)
    assert (row["requests"], row["refused"], row["failed"]) == (4, 1, 1)
    assert row["cost_inr"] > 0 and row["p95_ms"] > 0

    url = f"/api/admin/traces?team={name}&only=problems"
    traces = (await http.get(url, headers=ADMIN)).json()["traces"]
    assert [t["error_code"] for t in traces] == ["all_providers_failed", "invalid_request"]
    assert traces[0]["calls"][0]["provider"] == "groq"
    url = f"/api/admin/traces?find={traces[0]['id'][:13]}"
    assert len((await http.get(url, headers=ADMIN)).json()["traces"]) == 1


async def test_provider_health(http, redis, team: AdminTeam):  # noqa: F811
    async def groq() -> dict:
        data = (await http.get("/api/admin/metrics?hours=1", headers=ADMIN)).json()
        return next(p for p in data["providers"] if p["name"] == "groq")

    hello = [{"role": "user", "content": "hello"}]
    first = await team.ask(messages=hello)
    await saved(redis, first.headers["x-request-id"])
    before = await groq()
    assert before["state"] == "working" and before["p50_ms"] > 0

    # A chaos test and a mistake by the caller say nothing about the provider.
    await http.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {team.key}", "X-Tomato-Chaos": "fail-provider=groq"},
        json={"model": "auto", "messages": hello},
    )
    fake_provider.modes["groq"] = "400"
    last = await team.ask(messages=hello)
    await saved(redis, last.headers["x-request-id"])
    assert await groq() == before

    fake_provider.modes["groq"] = "500"
    last = await team.ask(messages=hello)
    await saved(redis, last.headers["x-request-id"])
    now = await groq()
    assert now["failed"] > before["failed"] and now["state"] == "failing"
    app.state.router.breakers["groq"].retry_at = 0.0
    assert (await groq())["state"] == "paused"


async def test_dashboard_files_are_served(http):
    assert (await http.get("/")).headers["location"] == "/dashboard/"
    assert "Tomato AI Platform" in (await http.get("/dashboard/")).text
    assert (await http.get("/dashboard/app.js")).status_code == 200


async def test_viewer_can_change_only_the_playground(http, team: AdminTeam):  # noqa: F811
    async def post(path: str, body: dict):
        return await http.post(f"/api/admin/teams/{path}", headers=VIEWER, json=body)

    playground = (await http.get("/api/admin/me", headers=VIEWER)).json()["playground"]
    assert (await post(f"{team.id}/keys", {})).status_code == 403
    assert (await post(f"{team.id}/prompts", {})).status_code == 403
    assert (await post(str(playground), {"budget_inr": 101})).status_code == 400
    assert (await post(str(playground), {"budget_inr": None})).status_code == 400
    assert (await post(str(playground), {"budget_inr": 50, "rpm": 30})).status_code == 200

    key = (await post(f"{playground}/keys", {})).json()["api_key"]
    run = {"prompt": "is-refund", "dataset": "refund-messages", "versions": [1, 2]}
    run["models"] = [m.name for m in app.state.settings.models[:2]]
    assert (await post(f"{playground}/evals", run)).status_code == 200
    promoted = await post(f"{playground}/prompts/is-refund/promote", {"version": 2})
    assert promoted.json() == {"name": "is-refund", "live_version": 2}
    answer = await http.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"prompt": {"name": "is-refund", "variables": {"text": "hi"}}},
    )
    assert answer.status_code == 200

    await app.state.redis.incrby(f"playground:{datetime.now(UTC):%Y-%m-%d}", 500)
    assert (await post(f"{playground}/keys", {})).status_code == 429
    await app.state.redis.delete(f"playground:{datetime.now(UTC):%Y-%m-%d}")


async def test_team_settings_and_keys_apply_at_once(http, team: AdminTeam):  # noqa: F811
    hello = [{"role": "user", "content": "hello"}]
    assert (await team.ask(messages=hello)).status_code == 200
    base = f"/api/admin/teams/{team.id}"

    async def change(**settings):
        return await http.post(base, headers=ADMIN, json=settings)

    assert (await change(budget_inr=0)).status_code == 200
    assert (await team.ask(messages=hello)).status_code == 429
    assert (await change(budget_inr=None, blocked_topics=["hello"])).status_code == 200
    assert (await team.ask(messages=hello)).json()["error"]["code"] == "blocked_topic"
    assert (await change(blocked_topics=[])).status_code == 200

    (key,) = (await http.get(f"{base}/keys", headers=ADMIN)).json()["keys"]
    second = (await http.post(f"{base}/keys", headers=ADMIN, json={})).json()["api_key"]
    assert (await http.post(f"{base}/keys/{key['id']}/revoke", headers=ADMIN)).status_code == 200
    assert (await http.post(f"{base}/keys/{key['id']}/revoke", headers=ADMIN)).status_code == 404
    assert (await team.ask(messages=hello)).status_code == 401
    team.key = second
    assert (await team.ask(messages=hello)).status_code == 200

    assert (await change()).status_code == 400
    assert (await change(rpm=0)).status_code == 400
    assert (await change(routing_policy="random")).status_code == 400
    missing = await http.post("/api/admin/teams/999999", headers=ADMIN, json={"rpm": 5})
    assert missing.status_code == 404
