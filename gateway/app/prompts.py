"""Saved prompts with versions and {{variables}}.

An app sends {"prompt": {"name": "refund-reply", "variables": {...}}} instead of the full text.
It gets the live version, so moving `live_version` changes every app's prompt with no deploy.
"""

import json
import re
import time
from dataclasses import dataclass

import asyncpg

from .errors import GatewayError, bad_request

VARIABLE = re.compile(r"\{\{\s*(\w+)\s*\}\}")
CACHE_SECONDS = 10  # a promotion reaches every request within this time


@dataclass(frozen=True)
class PromptVersion:
    name: str
    version: int
    messages: list[dict]


def check_messages(messages) -> None:
    if not isinstance(messages, list) or not messages:
        raise bad_request("'messages' must be a non-empty list.")
    for message in messages:
        if (
            not isinstance(message, dict)
            or message.get("role") not in ("system", "user", "assistant")
            or not isinstance(message.get("content"), str)
        ):
            raise bad_request("Each message needs a 'role' and a text 'content'.")


def render(prompt: PromptVersion, variables: dict) -> list[dict]:
    """Fill in the variables. All in one pass, so a value that contains {{x}} stays as it is."""
    needed = {name for m in prompt.messages for name in VARIABLE.findall(m["content"])}
    missing = sorted(needed - variables.keys())
    if missing:
        raise bad_request(
            f"Prompt '{prompt.name}' needs these variables: {', '.join(missing)}.",
            "missing_variables",
        )

    def fill(match: re.Match) -> str:
        value = variables[match[1]]
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)

    return [{**m, "content": VARIABLE.sub(fill, m["content"])} for m in prompt.messages]


class PromptStore:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool
        self.cache: dict[tuple, tuple[float, PromptVersion]] = {}

    async def get(self, team_id: int, name: str, version: int | None = None) -> PromptVersion:
        key = (team_id, name, version)
        cached = self.cache.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        row = await self.pool.fetchrow(
            """SELECT v.version, v.messages FROM prompts p
               JOIN prompt_versions v ON v.prompt_id = p.id
                    AND v.version = COALESCE($3, p.live_version)
               WHERE p.team_id = $1 AND p.name = $2""",
            team_id,
            name,
            version,
        )
        if row is None:
            which = "a live version" if version is None else f"version {version}"
            raise GatewayError(
                404,
                f"No prompt '{name}' with {which}.",
                "invalid_request_error",
                "prompt_not_found",
            )
        prompt = PromptVersion(name, row["version"], json.loads(row["messages"]))
        self.cache[key] = (time.monotonic() + CACHE_SECONDS, prompt)
        return prompt

    async def expand(self, team_id: int, body: dict) -> tuple[dict, PromptVersion | None]:
        """Replace the request's 'prompt' with its messages, before any the caller added."""
        wanted = body.get("prompt")
        if wanted is None:
            return body, None
        if not isinstance(wanted, dict) or not isinstance(wanted.get("name"), str):
            raise bad_request("'prompt' must be an object with a 'name'.")
        version = wanted.get("version")
        variables = wanted.get("variables") or {}
        if version is not None and (type(version) is not int or not 0 < version < 2**31):
            raise bad_request("'prompt.version' must be a whole number.")
        if not isinstance(variables, dict):
            raise bad_request("'prompt.variables' must be an object.")
        prompt = await self.get(team_id, wanted["name"], version)
        rest = {k: v for k, v in body.items() if k != "prompt"}
        rest["messages"] = render(prompt, variables) + (body.get("messages") or [])
        return rest, prompt

    async def add_version(self, team_id: int, name: str, messages: list[dict], note: str) -> int:
        """Save a new version. The first one goes live, later ones wait to be promoted."""
        async with self.pool.acquire() as conn, conn.transaction():
            # The update locks the row, so two saves at once cannot take the same number.
            prompt_id = await conn.fetchval(
                """INSERT INTO prompts (team_id, name) VALUES ($1, $2)
                   ON CONFLICT (team_id, name) DO UPDATE SET name = EXCLUDED.name RETURNING id""",
                team_id,
                name,
            )
            version = await conn.fetchval(
                """INSERT INTO prompt_versions (prompt_id, version, messages, note)
                   SELECT $1, COALESCE(max(version), 0) + 1, $2, $3
                   FROM prompt_versions WHERE prompt_id = $1 RETURNING version""",
                prompt_id,
                json.dumps(messages),
                note,
            )
            await conn.execute(
                "UPDATE prompts SET live_version = $2 WHERE id = $1 AND live_version IS NULL",
                prompt_id,
                version,
            )
        return version

    async def promote(self, team_id: int, name: str, version: int) -> None:
        """Make a version live. Going back to an old one works the same way."""
        await self.get(team_id, name, version)  # a clear 404 if it does not exist
        await self.pool.execute(
            "UPDATE prompts SET live_version = $3 WHERE team_id = $1 AND name = $2",
            team_id,
            name,
            version,
        )
        self.cache.pop((team_id, name, None), None)
