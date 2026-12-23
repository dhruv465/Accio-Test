"""Teams and their API keys."""

import hashlib
import secrets
import time
from dataclasses import dataclass, fields
from decimal import Decimal

import asyncpg

from .errors import GatewayError, invalid_key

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
    hide_people: bool


TEAM_COLUMNS = ", ".join(f"t.{f.name}" for f in fields(Team) if f.name != "key_id")


def to_team(row: asyncpg.Record) -> Team:
    values = dict(row)
    if values["budget_inr"] is not None:
        values["budget_inr"] = float(values["budget_inr"])
    values["blocked_topics"] = tuple(values["blocked_topics"])
    return Team(**values)


def no_team() -> GatewayError:
    return GatewayError(404, "No team with this id.", "invalid_request_error", "not_found")


def to_columns(settings: dict) -> list:
    """Money is stored exactly, so it cannot be a float."""
    return [
        Decimal(str(v)) if name == "budget_inr" and v is not None else v
        for name, v in settings.items()
    ]


def hash_key(api_key: str) -> str:
    # Keys are long and random, so a fast hash is safe here (unlike for passwords).
    return hashlib.sha256(api_key.encode()).hexdigest()


class TeamStore:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool
        # Saves a database trip per request. Changes made here empty it, so they apply at once.
        # The refund agent changes its own key from another process: that takes CACHE_SECONDS.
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
            f"""SELECT k.id AS key_id, {TEAM_COLUMNS}
                FROM api_keys k JOIN teams t ON t.id = k.team_id
                WHERE k.key_hash = $1 AND k.revoked_at IS NULL""",
            key_hash,
        )
        if row is None:
            self.cache.pop(key_hash, None)
            raise invalid_key()

        team = to_team(row)
        self.cache[key_hash] = (time.monotonic() + CACHE_SECONDS, team)
        return team

    async def get(self, team_id: int) -> Team:
        row = await self.pool.fetchrow(
            f"SELECT 0 AS key_id, {TEAM_COLUMNS} FROM teams t WHERE t.id = $1", team_id
        )
        if row is None:
            raise no_team()
        return to_team(row)

    async def create(self, **settings) -> tuple[int, str]:
        """Create a team with one key. The key is returned once and never stored."""
        # The column names come from our own code, never from a caller.
        columns = ", ".join(settings)
        values = ", ".join(f"${i}" for i in range(1, len(settings) + 1))
        async with self.pool.acquire() as conn, conn.transaction():
            team_id = await conn.fetchval(
                f"INSERT INTO teams ({columns}) VALUES ({values}) RETURNING id",
                *to_columns(settings),
            )
            api_key = await self.add_key(team_id, conn)
        return team_id, api_key

    async def add_key(self, team_id: int, conn: asyncpg.Connection | None = None) -> str:
        api_key = "tmt_" + secrets.token_urlsafe(32)
        await (conn or self.pool).execute(
            "INSERT INTO api_keys (team_id, key_hash, key_prefix) VALUES ($1, $2, $3)",
            team_id,
            hash_key(api_key),
            api_key[:8],
        )
        return api_key

    async def change(self, team_id: int, settings: dict) -> None:
        # As above, the column names come from our own code.
        columns = ", ".join(f"{name} = ${i}" for i, name in enumerate(settings, 2))
        changed = await self.pool.fetchval(
            f"UPDATE teams SET {columns} WHERE id = $1 RETURNING id", team_id, *to_columns(settings)
        )
        if changed is None:
            raise no_team()
        self.cache.clear()

    async def revoke_key(self, team_id: int, key_id: int) -> bool:
        revoked = await self.pool.fetchval(
            """UPDATE api_keys SET revoked_at = now()
               WHERE id = $1 AND team_id = $2 AND revoked_at IS NULL RETURNING id""",
            key_id,
            team_id,
        )
        self.cache.clear()
        return revoked is not None
