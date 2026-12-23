# Architecture

This describes what is built today. It grows as features land.

```mermaid
flowchart LR
  C[Caller with a team key] -->|HTTPS| X[Caddy]
  X --> G[Gateway, FastAPI]
  G -->|check key| P[(Postgres)]
  G -->|first choice| A[Provider 1]
  G -.->|if it fails| B[Provider 2 or 3]
  G -.->|trace, after the reply| R[(Redis stream)]
  R --> W[Trace worker]
  W --> P
```

## A request, step by step

1. `teams.py` hashes the bearer key and finds the team. The result is cached for 30 seconds.
2. `main.py` checks the few fields the gateway relies on. Other fields pass through unchanged.
3. `pii.py` hides personal details, and `people.py` hides names and addresses for teams that ask for it.
4. `limits.py` checks the rate limit and budgets, and holds an estimated cost.
5. `topics.py` refuses blocked words. Then `cache.py` looks for an earlier answer, and a match ends the request here.
6. For a team with blocked topics, a model checks the question.
7. `routing.py` orders the models. A known model name goes first; otherwise the team's policy decides.
8. `providers.py` calls the provider. On failure, the router retries once or tries the next model.
9. If the caller gave a JSON schema, `json_output.py` checks the reply.
10. The reply goes back in OpenAI format, as JSON or as a stream.
11. The real cost replaces the hold, and `traces.py` queues a trace. Both happen in the background, so the request is finished here.
12. In the background, traces move to a Redis stream. `trace_worker.py` saves them to Postgres in batches.

## Data model

- `teams`: name, whether names and addresses are hidden, routing policy, requests per minute, rupee and token budgets, cache threshold and expiry, blocked topics.
- `api_keys`: belongs to a team. Holds a SHA-256 hash and a short prefix, never the key itself.
- `prompts`, `prompt_versions`, `datasets`, `eval_runs`, `eval_results`: the prompt library and its test results, each owned by a team.
- `orders`, `refunds`, `agent_sessions`: mock data and conversations of the refund agent. Personal details are hidden before a conversation is stored.
- `experiments` and `feedback`: running and past comparisons, and which answers a team's app rated as good.
- `cache_entries`: a question, its vector and the answer, for one team. Expired rows are deleted every 5 minutes.
- `traces`: one row per request, with provider, tokens, rupee cost, latency and every provider call. It never holds prompt or reply text.

## Decisions and trade-offs

- **Fallback in a stream stops at the first chunk.** The gateway waits for one chunk before it sends anything. After that, switching provider would garble the reply, so the client gets an error event instead.
- **Provider errors are sorted into two groups.** 400, 413 and 422 mean the request is bad, so they go back to the caller. Everything else, including 401 and 404, moves to the next provider.
- **Requests are passed through, not modelled in full.** New OpenAI fields work without a code change. The cost is that some mistakes are caught by the provider, not by us.
- **Usage is always requested from the provider.** Budgets will need its token counts. Clients that did not ask for usage do not see it.
- **Keys use a fast hash.** They are 256-bit random values, so guessing is not practical and a slow password hash would only add latency.
- **Key lookups are cached for 30 seconds.** This saves a database trip per request. A revoked key can work for up to 30 seconds more.

## When a provider fails

| Failure | Retry the same provider? | Counts towards the breaker? |
| --- | --- | --- |
| 429, 500, 502, 503, 504 or a dropped connection | Once, after about 0.2 seconds | Yes |
| Any of those with `Retry-After` over 1 second | No, go to the next provider | Yes |
| Timeout | No, the caller has already waited | Yes |
| 401, 403, 404 | No, a retry cannot fix it | Yes |
| 400, 413, 422 | No, return the error to the caller | No |
| Stream breaks after it started | No, the caller gets an error event | Yes |

**Circuit breaker.** Five failures in a row open it, and the provider is skipped for 30 seconds. Then one trial call goes through. If it works, the breaker closes; if not, the 30 seconds start again.

- A skipped provider still appears in the trace, marked as skipped, so the trace says why another one answered. Skips do not count as failed calls.
- Breaker state lives in the gateway's memory. That avoids a network call per request, but several gateway processes would each learn about an outage separately.
- Chaos failures use their own breaker, so one team's test cannot cut other teams off from a healthy provider.

## Empty answers

Any chat can move between providers, even after the first turn. Apps send earlier answers back with all their fields, and Gemini refuses some that fal adds, so the gateway keeps only the fields that every provider accepts. Gemini also signs its tool calls and refuses a chat where the signature is missing, so the gateway adds [Google's stand-in value](https://ai.google.dev/gemini-api/docs/generate-content/thought-signatures) to calls that another provider made. In the other direction, it removes Gemini's signature.

Real tests showed that a model that thinks first can use up its token limit and return an empty answer with status 200. The gateway treats this as a failure and tries the next provider. A stream is held until the first real text arrives, so this works for streams too. The empty answer's tokens still count towards the budget, because the provider bills them. It does not count against the circuit breaker, because the provider is up.

## Budgets and rate limits

- **Rate limit:** Redis keeps the time of each request a key made in the last 60 seconds. Refused requests do not count.
- **Budget:** each request holds an estimated cost first, then the provider's token count decides the real cost. Budgets reset each calendar month, in Indian time. If Redis is slow to answer, the cost is sent up to three times and still counted once.
- **Parallel requests cannot race.** All checks run in one Lua script, which Redis never interrupts.
- **A team can go over by its last request.** We refuse a request when nothing is left, not when the estimate is larger than what is left. Otherwise a small budget could refuse requests that would have fitted.
- **If Redis is down, requests go through unchecked.** Stopping all 40 teams seemed worse. The spend caps on the provider accounts are the backstop.
- **fal has a hard stop of $4.50 in total.** `spend_cap.py` adds the most a call could cost before it is sent, and swaps it for the real cost afterwards. If the real cost never arrives, the higher number stays, so a mistake can only stop us too early. At the cap, or if Postgres cannot confirm it, requests go to the other provider. The count is in Postgres, because losing it would lift the cap. It covers only calls made through this gateway, not other uses of the same key.
- **With a cap, only known request fields are sent.** fal passes requests on to OpenRouter, where extra fields can switch on dearer models or paid web searches.
- **When the provider reports no usage**, for example because the client left, the tokens are estimated and the trace says so.
- **Test teams share a daily cap** (`EVAL_DAILY_INR`), because anyone can create one.

## Guardrails

- **Personal details are hidden first**, before limits, routing and tracing. Providers and traces only ever see placeholders such as `[PHONE]`.
- **Order IDs can look like phone numbers.** A number is kept when a word such as "order" or capital letters such as `ORD-` come just before it. "My order 9876543210" is kept even if the caller meant a phone number.
- **A bare 12-digit number** is hidden only if it passes the Aadhaar checksum, is written in groups of four, or follows the word Aadhaar.
- **Names and postal addresses are hidden only if the team asks** (`hide_people`, off by default, on for the refund agent). A chat app often needs the name: "what did I say my name was?" cannot be answered once it is hidden.
- **A blocked topic returns HTTP 400** with the code `blocked_topic`, in OpenAI's error format, so the official SDKs raise their normal error. The brief does not say what to return. We followed [Azure OpenAI](https://learn.microsoft.com/azure/ai-services/openai/concepts/content-filter), which answers a filtered prompt with a 400 too.
- **Blocked topics** use a free word match first, then ask the fastest model. This adds one model call to each request, but only for teams with blocked topics. If the check cannot be read, the request is refused.
- **Only what users wrote is checked for topics**, not system prompts, tool results or the model's reply.
- **JSON replies** are checked against the caller's schema. A bad reply goes back to the same model once, with the errors. A second bad reply is a 422 error.
- **A streamed JSON reply is held back until it passes**, so the caller waits longer for the first token.
- **Teams pay for these extra calls.** They count towards the budget and show in the trace.

## Semantic cache

- **Similarity alone gives wrong answers.** With our embedding model, "Convert Celsius to Fahrenheit" and "Convert Fahrenheit to Celsius" score 0.99, while "How do I get a refund?" and "How can I get my money back?" score 0.73. No threshold separates them.
- **So a match must also pass word checks:** the same numbers, names, negations, opposites (open and closed, before and after) and word order. This misses some good matches. A missed match costs a little money, and a wrong answer costs trust.
- **Everything else must be identical:** the team, model, system prompt, earlier messages, settings and blocked topics. Only the last question may differ.
- **Swapped words are a miss.** In a long question, changing "chicken" to "paneer" hardly moves the vector, so `same_meaning` also compares what the questions are about. This misses some good matches, such as "reset" and "change" my password. A wrong answer is worse than a second model call.
- **An extra detail can still slip through.** "Refund policy" and "refund policy for groceries" can match if their vectors are close enough. A team can raise its threshold, or send `X-Tomato-Cache: skip`.
- **A search compares at most the newest 2,000 answers** for the same team and context, so it stays fast as the table grows. A team with more different questions than that per hour would need an approximate vector index.
- **Never cached:** requests with tools, hidden personal details or a chaos header, questions over 128 tokens, and answers that were cut off.
- **The embedding model runs inside the gateway** (all-MiniLM-L6-v2, with 8-bit weights, 23 MB). It takes about 2 ms of processor time per question, and needs no network call. It is trained mostly on English, so Hindi questions will match less often.
- **A hit still counts towards requests per minute**, but costs no money and reports zero tokens.

## Prompts and evals

- **A saved version never changes.** An edit is a new version, so old eval results stay true.
- **Promoting moves one pointer** (`prompts.live_version`). Requests read the live version from a cache that lasts 10 seconds, so no deploy is needed. Rolling back is the same step.
- **Evals pin each call to one model**, with no fallback and temperature 0. An answer from another model would spoil the comparison.
- **A failed call counts as a wrong answer**, and the number of errors is shown beside the accuracy.
- **Grading is plain code**: exact match, contains, or equal JSON. It is cheap and repeatable, but cannot judge tone or free text.
- **Eval calls use the team's budget** and appear in its traces with the policy `eval`.
- **A run lives in the gateway process.** A restart stops it, and it is then marked as failed.

## Refund agent

- **It is an ordinary client of the gateway**, in its own process with its own team, key and budget. Its model calls get routing, limits, guardrails and traces like any other.
- **The model chooses, the code decides.** The refund rules are in `issue_refund`, so no wording in a chat can get around them.
- **One refund per order** is enforced by the database key, even if the model asks twice at once.
- **Refunds belong to a conversation**, so each visitor starts with fresh mock orders. A real system would tie orders to a signed-in customer.
- **At most 6 model calls per message**, so a confused model cannot loop and spend money.

## Tracing trade-offs

- **A request never waits for tracing.** If the queue is full or Redis is down, the trace is dropped and counted in `/healthz`.
- **A saved trace is not repeated.** The worker acknowledges a trace only after saving it. After a crash it reads the trace again, and the trace ID stops a second copy.
- **Traces can still be lost** if the gateway is killed before its in-memory queue reaches Redis.
- **Cost uses the provider's token counts**, our price table and a fixed exchange rate, all set in `config/models.json`.

## Dashboard

- **It is plain HTML and JavaScript served by the gateway**, with no framework and no build step. That keeps the small server free and the code short, but a larger team would outgrow it.
- **Refusals are not errors.** A request stopped by a limit or a blocked topic is counted apart, because the gateway did its job. The error rate is failed requests divided by the rest.
- **Percentiles are worked out from raw traces** on each view. This is exact, but it slows down with millions of rows. The next step would be totals saved per minute.
- **Provider health comes from real calls.** The Overview shows if a provider's last call worked, if the circuit breaker has paused it, or if its spending limit is used up. Chaos tests, evals and mistakes by the caller are left out, because they say nothing about the provider.
- **Two access tokens:** the admin one can change everything. The viewer one is public: it can look, and it can change only the `playground` team, so that visitors can try prompts and evals. That team spends at most ₹100 a month, and the viewer token can make at most 500 changes a day.
- **Settings and keys apply from the next request.** The gateway remembers a key for 30 seconds, and a change on the admin screens clears that memory.

## Backups

- **`deploy/backup.sh` saves the database every day** and keeps the last 7 days. These files help after a bad change, but not if the server is lost.
- **A Mac copies the newest file every day** and checks its checksum, so one copy is off the server. It only runs when the Mac is on, and from its usual network. For real use the copies should go to separate cloud storage.

## Experiments

- **A/B routing only changes which model is tried first.** Fallback, limits and guardrails work as usual. An answer that came from fallback still counts for the group it was meant for, or a model that fails often would look better than it is.
- **A person stays in one group.** The group comes from a hash of the experiment and the `user` field. Without `user`, each request is split on its own.
- **The two groups never share cached answers,** because the model name is part of the cache key. Cached answers are left out of the results.
- **A shadow copy cannot hurt real traffic.** It starts after the real answer, at most 20 run at once, and its failures count on a separate circuit breaker. It does use the team's budget and the provider's rate limit.
- **Shadow answers are compared, not stored.** The gateway keeps only a similarity score for the first 128 tokens, about 100 English words. A low score means the answers differ, not that one is wrong.
- **Requests that name a model take no part,** because the caller has already chosen.

## MCP server

- **It shows the dashboard's numbers to an AI assistant.** Both call the same functions in `metrics.py`, so they cannot disagree.
- **Every tool only reads.** An assistant can be misled by text it reads elsewhere, so it gets no tool that changes a team, a prompt or a budget. Traces hold no prompt or reply text, so there is nothing private to leak.
- **It keeps no session** between calls, so a gateway restart does not disturb anyone. Calls from web pages, which carry an `Origin` header, are refused.

## Known limits

- Names and postal addresses are found only from the words around them (`people.py`), such as "my name is" or a flat number followed by a street. "Asha here" and "I am Asha" are missed, and a menu line such as "Name: Butter Chicken" is hidden by mistake. A language model would find more, but it would slow every request.
- Spend totals live only in Redis. They survive a restart, but losing the Redis volume resets them.
- `speed_rank` and `quality_rank` in `config/models.json` are starting guesses, not measurements.
- Prices in that file are set by hand and must be checked against each provider's page. The exchange rate is the [Federal Reserve figure](https://fred.stlouisfed.org/graph/?id=DEXINUS) for 11 December 2026.
