"""Teams and their API keys."""

import hashlib
import secrets
import time
from dataclasses import dataclass

import asyncpg

from .errors import invalid_key

CACHE_SECONDS = 30


@dataclass(frozen=True)
class Team:
    id: int
    key_id: int
    name: str
    routing_policy: str
    rpm: int | None
    budget_inr: float | None
    token_budget: int | None
    blocked_topics: tuple[str, ...]
    is_eval: bool
    cache_threshold: float
    cache_ttl_seconds: int


def hash_key(api_key: str) -> str:
    # Keys are long and random, so a fast hash is safe here (unlike for passwords).
    return hashlib.sha256(api_key.encode()).hexdigest()


class TeamStore:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool
        # Saves a database trip per request. A revoked key works for up to CACHE_SECONDS more.
        self.cache: dict[str, tuple[float, Team]] = {}

    async def authenticate(self, authorization: str | None) -> Team:
        scheme, _, api_key = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not api_key.strip():
            raise invalid_key()
        key_hash = hash_key(api_key.strip())

        cached = self.cache.get(key_hash)
        if cached and cached[0] > time.monotonic():
            return cached[1]

        row = await self.pool.fetchrow(
            """SELECT t.id, k.id AS key_id, t.name, t.routing_policy, t.rpm, t.budget_inr,
                      t.token_budget, t.blocked_topics, t.is_eval,
                      t.cache_threshold, t.cache_ttl_seconds
               FROM api_keys k JOIN teams t ON t.id = k.team_id
               WHERE k.key_hash = $1 AND k.revoked_at IS NULL""",
            key_hash,
        )
        if row is None:
            self.cache.pop(key_hash, None)
            raise invalid_key()

        team = Team(
            id=row["id"],
            key_id=row["key_id"],
            name=row["name"],
            routing_policy=row["routing_policy"],
            rpm=row["rpm"],
            budget_inr=None if row["budget_inr"] is None else float(row["budget_inr"]),
            token_budget=row["token_budget"],
            is_eval=row["is_eval"],
            cache_threshold=row["cache_threshold"],
            cache_ttl_seconds=row["cache_ttl_seconds"],
            blocked_topics=tuple(row["blocked_topics"]),
        )
        self.cache[key_hash] = (time.monotonic() + CACHE_SECONDS, team)
        return team

    async def create_eval_team(
        self,
        rpm: int | None,
        budget_inr: float | None,
        blocked_topics: list[str],
        cache_threshold: float,
        cache_ttl_seconds: int,
    ) -> str:
        """Create a team with one key. The key is returned once and never stored."""
        api_key = "tmt_" + secrets.token_urlsafe(32)
        async with self.pool.acquire() as conn, conn.transaction():
            team_id = await conn.fetchval(
                """INSERT INTO teams (name, rpm, budget_inr, blocked_topics, is_eval,
                                      cache_threshold, cache_ttl_seconds)
                   VALUES ($1, $2, $3::float8::numeric, $4, TRUE, $5, $6) RETURNING id""",
                f"eval-{secrets.token_hex(6)}",
                rpm,
                budget_inr,
                blocked_topics,
                cache_threshold,
                cache_ttl_seconds,
            )
            await conn.execute(
                "INSERT INTO api_keys (team_id, key_hash, key_prefix) VALUES ($1, $2, $3)",
                team_id,
                hash_key(api_key),
                api_key[:8],
            )
        return api_key
