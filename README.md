# Tomato AI Platform

An OpenAI-compatible LLM gateway for Tomato's product teams. Built for India AI Open, Round 2 (AI Engineer, Scale).

**Live:** https://16-4-95-30.sslip.io. It runs with Docker Compose on one AWS EC2 server in Mumbai.

**Test login for the dashboard:** use the access token `tomato-viewer`. It can look at everything, and it can change one team, `playground`: edit its settings, add a key, save and promote prompts, run an eval, or start an experiment. That team has a small budget. For an API key, call `POST /api/eval/team` as shown below.

## Feature status

| Item | Status |
| --- | --- |
| M1 Gateway: streaming, tool calls, several providers, per-team keys | Built, tested with real and fake providers |
| M2 Routing and resilience | Built, tested with real and fake providers: three policies, retries with backoff, fallback, circuit breaker and the chaos header |
| M3 Budgets and rate limits | Built, tested with real and fake providers: requests per minute per key, monthly rupee and token budgets per team, clear 429 errors |
| M4 Semantic cache | Built, tested with real and fake providers: a local embedding model, a threshold and expiry time per team, answers never shared between teams. Hits and misses are recorded per request; the hit rate is on the dashboard |
| M5 Guardrails | Built, tested with real and fake providers: phone, email, Aadhaar and PAN hidden before the provider and the traces, names and postal addresses too if the team asks (found from the words around them, so some are missed), blocked topics per team, JSON schema check with one repair try |
| M6 Prompt registry and evals | Built, tested with real and fake providers: versions with variables, datasets with three graders, versions compared across models on accuracy, latency and cost, promote or roll back with one click or call |
| M7 Observability | Built: every request is traced, and the dashboard shows p50 and p95 latency, error rate, spend by team, cache hit rate and each provider call |
| M8 Refund agent | Built, tested with real and fake providers: looks up mock orders and issues refunds, with every model call going through the gateway and traced |
| G1 Admin screens | Built: create teams, change their budgets, limits, routing and rules, and add or revoke keys. Changes apply from the next request |
| G2 Load test | Done: 21 to 48 ms added at p95 with 50 streams. See [Load test](#load-test) |
| Bonus: MCP server | Built: an AI assistant can ask about spend, speed, failed requests and prompt versions, at `/mcp` |
| Bonus: Hindi personal details | Built: Hindi digits, and numbers written as words in Hindi, Hinglish or English, such as "nau aath saat" |
| Bonus: A/B routing | Built: splits a team's traffic between two models and compares error rate, latency, cost and ratings while it runs |
| G3 Shadow traffic | Built: copies a share of requests to another model in the background, and reports its speed, cost, failures and how similar its answers are |

## Run it

You need Docker and keys for at least two of Gemini, fal, OpenAI and Groq. The live link uses fal (GPT-6 Luna) and Gemini (3.5 Flash-Lite). fal stops at a total of $4.50: see `spend_cap_usd` in `config/models.json`. To use Groq, also add `GROQ_API_KEY` to `docker-compose.yml`.

```sh
cp .env.example .env   # then fill it in
docker compose up -d --build
```

The gateway listens on `http://localhost:8000`. On a server with a domain pointing at it, set `SITE_DOMAIN` in `.env` and add HTTPS:

```sh
docker compose --profile live up -d --build
```

## Try it

```sh
curl -X POST localhost:8000/api/eval/team -d '{"rpm": 60, "budget_inr": 10}'   # returns {"api_key": "tmt_..."}

curl -N localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer tmt_..." \
  -d '{"model": "auto", "stream": true, "messages": [{"role": "user", "content": "Hello"}]}'
```

Add `-H "X-Tomato-Chaos: fail-provider=gemini"` to see fallback. The `X-Tomato-Provider` and `X-Tomato-Attempts` response headers show who answered.

Ask the same thing in other words to see the cache: `X-Tomato-Cache` says `hit`, `miss` or `skip`. Send `X-Tomato-Cache: skip` to force a new answer. `POST /api/eval/team` also accepts `cache_threshold` (0 to 1) and `cache_ttl_seconds` (0 turns the cache off).

## Saved prompts and evals

Set `ADMIN_TOKEN` in `.env`, then use it as the bearer token for `/api/admin`:

```sh
A='Authorization: Bearer <ADMIN_TOKEN>'; T=localhost:8000/api/admin/teams
curl -H "$A" $T -d '{"name": "support"}'                      # returns {"id": 1, "api_key": "tmt_..."}
curl -H "$A" $T/1/prompts -d '{"name": "is-refund", "messages": [{"role": "user", "content": "Is this a refund request? Answer yes or no. {{text}}"}]}'
curl -H "$A" $T/1/datasets -d '{"name": "refunds", "grader": "exact", "items": [{"variables": {"text": "money back"}, "expected": "yes"}]}'
curl -H "$A" $T/1/evals -d '{"prompt": "is-refund", "dataset": "refunds", "versions": [1], "models": ["gemini-3.5-flash-lite", "openai/gpt-6-luna"]}'
curl -H "$A" $T/1/evals/1                                     # accuracy, latency and cost
curl -H "$A" $T/1/prompts/is-refund/promote -d '{"version": 1}'
```

An app then sends `{"prompt": {"name": "is-refund", "variables": {"text": "..."}}}` to `/v1/chat/completions` instead of `messages`, and always gets the live version.

## Compare two models on real traffic

Start an experiment on the dashboard's Experiments page, or through the API:

```sh
curl localhost:8000/api/admin/teams/1/experiments -H "Authorization: Bearer $ADMIN_TOKEN" \
  -d '{"kind": "ab", "model_a": "openai/gpt-6-luna", "model_b": "gemini-3.5-flash-lite", "percent": 30}'
```

With `"kind": "shadow"` and no `model_a`, callers keep getting the normal answer and model B only gets a copy. Send `user` in a chat request to keep each person on one model. Your app can rate an answer with the team's key: `POST /v1/feedback {"request_id": "<X-Request-Id>", "good": true}`.

## Refund agent

It answers on port 8001, or under `/api/agent` on the live link. `GET /api/agent/orders` lists the mock orders.

```sh
curl localhost:8001/api/agent/refund -d '{"message": "My biryani came cold. Order ORD-1001"}'
```

The answer shows each tool call and the trace id of each model call. Send its `session_id` back to continue the conversation.

## Ask an AI assistant about the gateway

`/mcp` is an MCP server with four tools: `usage_summary`, `find_requests`, `explain_request` and `compare_prompt_versions`. They only read, and take the same tokens as the dashboard. To add it to Claude Code:

```sh
claude mcp add --transport http tomato https://16-4-95-30.sslip.io/mcp --header "Authorization: Bearer tomato-viewer"
```

Then ask something like "Which team spent the most today, and why did its last request fail?"

## Check a running gateway

This tries every feature above on a live link, the way a visitor would. It needs only Python, and makes about 60 small model calls.

```sh
python3 scripts/check_live.py https://16-4-95-30.sslip.io
```

## Run the tests

The tests need two local services:

- Postgres, where the `postgres` user can create databases. Set `TEST_ADMIN_DATABASE_URL` if yours is not at `127.0.0.1:5432`.
- Redis. The tests clear database 15 on `127.0.0.1:6379`; set `TEST_REDIS_URL` to use another.

```sh
cd gateway && uv sync
# once: the embedding model for the cache
uv run --no-project --with onnx==1.24.0 --with onnxruntime==1.32.0 python get_model.py ../model
uv run pytest
```

## Load test

`loadtest/` starts a separate copy of the stack with its own database and a **fake provider**, so it costs nothing and does not touch real data. The fake provider waits 300 ms, then streams 40 pieces of text over about two seconds.

```bash
load="docker compose -f docker-compose.yml -f loadtest/compose.yml --profile load"
$load build && $load run --rm load
$load down -v   # removes only the load test's own containers and data
```

Every question is different, so each request goes through the whole path: limits, a cache search that finds nothing, routing and tracing. The `Server-Timing` response header shows how long each step took, and the test adds these up for the slowest requests. "Added time" is the time to the first text, minus the time the fake provider took.

**The target of 50 ms at p95 is met with 50 streams at once** on the live server, an AWS c7i-flex.large (2 CPUs, 4 GB). These are all the runs we made on it, on 23 December 2026, for 40 seconds each. The load generator and the fake provider ran on a second server in the same network. No request failed.

| Added before the first text | p50 | p95 | p99 | Failed |
| --- | --- | --- | --- | --- |
| 50 streams, run 1 | 11 ms | 26 ms | 45 ms | 0 of 1,058 |
| 50 streams, run 2 | 12 ms | 24 ms | 58 ms | 0 of 1,059 |
| 50 streams, run 3 | 13 ms | 48 ms | 156 ms | 0 of 1,044 |
| 50 streams, run 4 | 12 ms | 25 ms | 66 ms | 0 of 1,058 |
| 50 streams, run 5 | 13 ms | 21 ms | 35 ms | 0 of 1,053 |
| 50 streams, run 6 | 12 ms | 23 ms | 57 ms | 0 of 1,058 |
| 100 streams, one run | 18 ms | 80 ms | 303 ms | 0 of 2,092 |

**What breaks first with more load:** the slowest requests. With 100 streams, p95 is already over 50 ms, although the processor is only about 42% busy (22% with 50 streams). We think this is because the gateway is one Python process, where one busy moment makes every stream wait, but we have not measured that. On the first server, the slowest steps were the embedding and the cache search.

### Before: a smaller server missed the target

The first server was a t3.small (2 shared CPUs, 2 GB). In the first three rows, the load generator ran on the same server.

| Added before the first text | p50 | p95 | p99 | Failed |
| --- | --- | --- | --- | --- |
| First version, best run | 217 ms | 552 ms | 628 ms | 0 of 943 |
| After the speed work, best run | 37 ms | 131 ms | 275 ms | 0 of 1,034 |
| After the speed work, worst run | 44 ms | 182 ms | 365 ms | 0 of 1,021 |
| Load from a second server, run 1 | 25 ms | 119 ms | 225 ms | 0 of 1,050 |
| Load from a second server, run 2 | 28 ms | 322 ms | 1,637 ms | 0 of 1,000 |
| Load from a second server, run 3 | 21 ms | 54 ms | 91 ms | 0 of 1,056 |
| After moving to other AWS hardware, run 1 | 24 ms | 179 ms | 1,052 ms | 0 of 1,023 |
| After moving, run 2 | 25 ms | 248 ms | 971 ms | 0 of 1,025 |
| After moving, run 3 | 29 ms | 277 ms | 780 ms | 0 of 1,026 |
| After moving, run 4 | 22 ms | 108 ms | 404 ms | 0 of 1,037 |
| After moving, run 5 | 26 ms | 147 ms | 526 ms | 0 of 1,039 |

In the first seconds of every minute, AWS gave up to 65% of that server's processor time to someone else (`st` in `vmstat`). It happened with no load too, and it stayed after we moved to other hardware of the same type. On the c7i-flex.large it is 0 to 1%. With 100 streams, the t3.small reached 312 and 909 ms at p95.

## AI usage log

| Date | Where AI was used | How it was checked |
| --- | --- | --- |
| 22 Dec 2026 | Claude Code wrote the build plan and the first version of the gateway, schema, Docker setup, tests and docs | Automated tests with the official OpenAI SDK, and a run of the full Docker stack with fake providers |
| 22 Dec 2026 | Claude Code added retries, backoff and the circuit breaker | Automated tests for each failure type, breaker recovery and 40 parallel chaos requests |
| 23 Dec 2026 | Claude Code added the trace queue, the trace worker and the traces table | Automated tests, including a worker crash, Redis being down and a client leaving mid-stream |
| 23 Dec 2026 | Claude Code added rate limits, budgets and usage accounting | Automated tests with 30 to 40 parallel requests, failed requests, abandoned holds and Redis being down |
| 23 Dec 2026 | Claude Code deployed the stack to AWS, and fixed a false timeout in the trace worker found there | Checks against the live link, a server reboot, and a new test that fails without the fix |
| 23 Dec 2026 | Claude Code added the guardrails | Automated tests with order IDs that look like phone numbers, paraphrased topics, and bad JSON in plain and streamed replies |
| 23 Dec 2026 | Claude Code added the semantic cache | Measured similarity on 19 question pairs. Opposite questions scored up to 0.99, so it added word checks, tested on 10 such pairs |
| 23 Dec 2026 | Claude Code added the prompt registry and evals | Automated tests with two versions on two models, a failing model, ten saves at once, and promote and rollback |
| 23 Dec 2026 | Claude Code added the refund agent | Automated tests where the model asks for refunds the rules do not allow, repeats a refund, sends broken tool calls and never stops |
| 23 Dec 2026 | Claude Code built the dashboard and admin screens | Tests of the numbers behind it, and screenshots of every page in light, dark and phone width |
| 23 Dec 2026 | Claude Code tested Gemini and Groq on the live link, and found that 2 of 19 Groq answers were empty | The gateway now moves on to the next provider, with tests for plain and streamed replies |
| 23 Dec 2026 | Claude Code wrote the load test, which showed that the cache search was slow and could match two questions that differ by one word | Timed each step, then fixed both: new tests for swapped words, and the same load test before and after |
| 23 Dec 2026 | Claude Code added the MCP server and hiding of numbers written as words | Tests with the official MCP client, and Hindi, Hinglish and English examples. A speed check found that very long words froze the email search; fixed, with a test |
| 23 Dec 2026 | Claude Code cut the gateway's processor use by about 45% after the first load test missed its target | A profile of the gateway under load, the same test before and after each change, and a comparison of the small and full embedding models on 33 question pairs |
| 23 Dec 2026 | Claude Code added A/B routing and shadow traffic | Tests of the split on 5,000 users, fallback, ratings, a slow and a failing shadow model, and screenshots of the page |
| 23 Dec 2026 | Claude Code repeated the load test from a second server, and found that a few costs were lost when Redis was slow to answer | Processor figures for each second on both servers. Costs are now sent again, with a test that they are counted only once |
| 23 Dec 2026 | Claude Code replaced Groq with fal, and added a hard stop on what the gateway can spend there | Tests with parallel calls near the cap, failed calls, a call whose cost is never reported, and the database being down. Real requests on the live link then found two problems, both fixed: a refund chat could not move from fal to Gemini, and hidden thinking cut some answers short |
| 23 Dec 2026 | Claude Code redesigned the dashboard. The look is inspired by "Sixpence", a finance dashboard template from renderloop.store found on 21st.dev. None of its code is used: the styles, charts and icons here were written for this project | Screenshots of every page in light, dark and phone width, and a colour-blindness check of the chart colours |
| 23 Dec 2026 | Claude Code reviewed the new dashboard and fixed what it found: provider health now comes first, models sit side by side, orange only marks problems, and all pages share the same inputs, dropdowns and icons | A test that chaos tests and caller mistakes do not count against a provider, and screenshots of every page in light, dark and phone width |
| 23 Dec 2026 | Claude Code added the daily database backup | A backup made on the live server was restored into an empty database, and all 16 tables had the same number of rows |
| 23 Dec 2026 | Claude Code added hiding of names and postal addresses as a team setting | 42 examples in English, Hinglish and Hindi, half of them ordinary text that must stay, and a speed check on very long text. A faster way to read provider streams was measured too and left out, because it made no clear difference |
| 23 Dec 2026 | Claude Code moved the live link to a faster server after the speed target was missed on the small one | The same load test, six times with 50 streams and once with 100. Every run is in the table above |
| 23 Dec 2026 | Claude Code compared the build with the brief line by line. It added settings and key management to the admin screens, and a playground team that the public login may change | Tests that the public login can change nothing else, and `scripts/check_live.py` against the live link |
| 23 Dec 2026 | The live check found that a trace did not say when a provider was skipped by the circuit breaker. Claude Code fixed it | A test that failed before the fix, and the live check again |
