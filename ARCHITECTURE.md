# Architecture

This describes what is built today. It grows as features land.

```mermaid
flowchart LR
  C[Caller with a team key] -->|HTTPS| X[Caddy]
  X --> G[Gateway, FastAPI]
  G -->|check key| P[(Postgres)]
  G -->|first choice| A[Provider 1]
  G -.->|if it fails| B[Provider 2 or 3]
```

## A request, step by step

1. `teams.py` hashes the bearer key and finds the team. The result is cached for 30 seconds.
2. `main.py` checks the few fields the gateway relies on. Other fields pass through unchanged.
3. `routing.py` orders the models. A known model name goes first; otherwise the team's policy decides.
4. `providers.py` calls the provider. On failure, the router retries once or tries the next model.
5. The reply goes back in OpenAI format, as JSON or as a stream.

## Data model

- `teams`: name, routing policy, requests per minute, rupee budget, blocked topics.
- `api_keys`: belongs to a team. Holds a SHA-256 hash and a short prefix, never the key itself.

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

- Breaker state lives in the gateway's memory. That avoids a network call per request, but several gateway processes would each learn about an outage separately.
- Chaos failures use their own breaker, so one team's test cannot cut other teams off from a healthy provider.

## Known limits

- `speed_rank` and `quality_rank` in `config/models.json` are starting guesses, not measurements.
- Prices in that file are set by hand and must be checked against each provider's page.
