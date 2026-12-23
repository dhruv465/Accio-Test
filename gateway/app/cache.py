"""Reuses an earlier answer when a team asks the same thing again in other words.

A wrong answer is far worse than a missed one, so a match needs all of this:
1. The same team, and the same request apart from the last question.
2. Question vectors at least as similar as the team's threshold.
3. `same_meaning`: the same numbers, names, negations and word order, and no word swapped for
   another. Vectors alone miss these. "Is it open?" and "Is it closed?" score 0.93.
"""

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

import asyncpg
import numpy as np

from .embeddings import Embedder
from .teams import Team

log = logging.getLogger("gateway.cache")

CANDIDATES = 5
NEWEST = 2000  # answers compared in one search

# If one question has one of these and the other does not, they ask different things.
DECISIVE_WORDS = """not no never none without nothing nobody neither except only
    before after since until open opened closed close shut on off up down in out into from
    over under above below more less most least fewer max min maximum minimum high low higher lower
    highest lowest best worst good bad cheap cheapest expensive fast fastest slow slowest
    first last next previous start stop end begin enable disable add remove increase decrease
    buy sell accept reject allow allowed block blocked include exclude with veg nonveg
    today tomorrow yesterday now later morning night weekday weekend daily weekly monthly yearly
    he she his her male female old new big small hot cold left right true false
    why who when where"""
DECISIVE = set(DECISIVE_WORDS.split())
NOT_CONTRACTED = re.compile(
    r"\b(can|won|don|doesn|didn|isn|aren|wasn|weren|shouldn|couldn|wouldn|hasn|haven)['’]?t\b"
)
# Too common to say anything about word order.
FILLER_WORDS = """a an the is are was were be do does did can could would should will may i me my you your we
    our it its this that there please tell about of for to and or what which how s"""
FILLER = set(FILLER_WORDS.split())
# Ways to ask that do not change what is asked.
ASKING_WORDS = """explain describe define give share show name list get process steps way ways
    know want need help like please some any hi hello hey thanks"""
ASKING = set(ASKING_WORDS.split())
# Word stems, as `subjects` makes them.
SAME_WORD = {"charg": "fe", "cost": "fe", "pric": "fe", "purchas": "order", "advic": "tip"}


@dataclass(frozen=True)
class Lookup:
    """What is needed to store the answer later, if there was no match."""

    context_hash: str
    question: str
    embedding: np.ndarray


@dataclass(frozen=True)
class Hit:
    reply: dict
    provider: str
    model: str
    similarity: float


def words(text: str) -> list[str]:
    text = NOT_CONTRACTED.sub(r"\1 not", text.lower()).replace("cannot", "can not")
    return re.findall(r"\w+", text)


def names(text: str) -> set[str]:
    """Capitalised words, except at the start of a sentence, where any word has a capital."""
    return {w.lower() for w in re.findall(r"(?<![.?!\n] )(?<!^)(?<!\w)[A-Z]\w+", text)}


def subjects(ws: list[str]) -> set[str]:
    """What the question is about, in a simple form: "charges" and "fee" are the same."""
    found = set()
    for word in set(ws) - FILLER - ASKING:
        for ending in ("ing", "ed", "s"):
            if word.endswith(ending) and len(word) > len(ending) + 2:
                word = word.removesuffix(ending)
                break
        word = word.removesuffix("e")
        found.add(SAME_WORD.get(word, word))
    return found


def same_meaning(a: str, b: str) -> bool:
    a_words, b_words = words(a), words(b)
    if a_words == b_words:
        return True
    a_set, b_set = set(a_words), set(b_words)

    def codes(ws: list[str]) -> list[str]:  # 1234, but also ids such as ord7f
        return [w for w in ws if any(c.isdigit() for c in w)]

    if codes(a_words) != codes(b_words):
        return False
    if (a_set & DECISIVE) != (b_set & DECISIVE):
        return False
    if not names(a) <= b_set or not names(b) <= a_set:
        return False
    # In a long question, swapping one word hardly moves the vector: "... for my chicken order" and
    # "... for my paneer order". An extra word on one side only is fine.
    a_about, b_about = subjects(a_words), subjects(b_words)
    if a_about - b_about and b_about - a_about:
        return False
    # "Celsius to Fahrenheit" and "Fahrenheit to Celsius" use the same words.
    shared = (a_set & b_set) - FILLER
    return [w for w in a_words if w in shared] == [w for w in b_words if w in shared]


def split_question(body: dict, team: Team) -> tuple[str, str] | None:
    """Return (hash of everything else, last question), or None if this must not be cached."""
    messages = body["messages"]
    question = messages[-1].get("content")
    if messages[-1]["role"] != "user" or not isinstance(question, str) or not question.strip():
        return None
    # Tools can act or read live data, so an old answer could be wrong.
    if body.get("tools") or body.get("functions") or any(m["role"] == "tool" for m in messages):
        return None
    if (body.get("n") or 1) != 1 or body.get("logprobs"):
        return None
    rest = {k: v for k, v in body.items() if k not in ("messages", "stream", "stream_options")}
    # A change to the team's rules must not bring back answers from before it.
    rest |= {"before": messages[:-1], "policy": team.routing_policy, "topics": team.blocked_topics}
    text = json.dumps(rest, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest(), question


class SemanticCache:
    def __init__(self, pool: asyncpg.Pool, embedder: Embedder):
        self.pool = pool
        self.embedder = embedder
        self.storing: set[asyncio.Task] = set()

    async def find(
        self, team: Team, body: dict, step: Callable[[str], None]
    ) -> tuple[Hit | None, Lookup | None]:
        """No Lookup means this request must not use the cache at all."""
        parts = split_question(body, team) if team.cache_ttl_seconds else None
        embedding = await self.embedder.embed(parts[1]) if parts else None
        step("embedding")
        if embedding is None:
            return None, None
        lookup = Lookup(*parts, embedding)
        try:
            # The index narrows this to one team and context. NEWEST puts a ceiling on the work.
            # The inner SELECT around $3 matters: without it, Postgres reads the text of the
            # vector again for every row.
            rows = await self.pool.fetch(
                """SELECT question, reply, provider, model, 1 - distance AS sim
                   FROM (SELECT question, reply, provider, model,
                                embedding <=> (SELECT $3::text::vector) AS distance
                         FROM cache_entries
                         WHERE team_id = $1 AND context_hash = $2
                           AND created_at > now() - make_interval(secs => $4)
                         ORDER BY created_at DESC LIMIT $6) newest
                   ORDER BY distance LIMIT $5""",
                team.id,
                lookup.context_hash,
                as_vector(embedding),
                team.cache_ttl_seconds,
                CANDIDATES,
                NEWEST,
            )
        except (asyncpg.PostgresError, OSError) as exc:
            log.warning("cache lookup failed: %s", type(exc).__name__)
            return None, None
        step("cache_search")
        for row in rows:
            if row["sim"] >= team.cache_threshold and same_meaning(
                lookup.question, row["question"]
            ):
                reply = json.loads(row["reply"])
                return Hit(reply, row["provider"], row["model"], round(row["sim"], 3)), lookup
        return None, lookup

    def store(self, team: Team, lookup: Lookup, reply: dict, provider: str, model: str) -> None:
        """Runs in the background. Only complete, ordinary answers are kept."""
        choice = reply["choices"][0]
        message = choice.get("message") or {}
        if choice.get("finish_reason") != "stop" or not message.get("content"):
            return
        kept = {"role": "assistant", "content": message["content"]}
        task = asyncio.create_task(self._store(team.id, lookup, json.dumps(kept), provider, model))
        self.storing.add(task)
        task.add_done_callback(self.storing.discard)

    async def _store(self, team_id: int, lookup: Lookup, reply: str, provider: str, model: str):
        try:
            await self.pool.execute(
                """INSERT INTO cache_entries
                       (team_id, context_hash, question, embedding, reply, provider, model)
                   VALUES ($1, $2, $3, $4::text::vector, $5, $6, $7)""",
                team_id,
                lookup.context_hash,
                lookup.question,
                as_vector(lookup.embedding),
                reply,
                provider,
                model,
            )
        except (asyncpg.PostgresError, OSError) as exc:
            log.warning("could not store an answer: %s", type(exc).__name__)

    async def drain(self) -> None:
        await asyncio.gather(*self.storing)

    async def clean_up(self) -> None:
        """Background task that deletes expired answers every few minutes."""
        while True:
            try:
                await self.pool.execute(
                    """DELETE FROM cache_entries c USING teams t WHERE t.id = c.team_id
                       AND c.created_at < now() - make_interval(secs => t.cache_ttl_seconds)"""
                )
            except (asyncpg.PostgresError, OSError) as exc:
                log.warning("cache clean-up failed: %s", type(exc).__name__)
            await asyncio.sleep(300)


def as_vector(embedding: np.ndarray) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in embedding.tolist()) + "]"


def as_reply(hit: Hit) -> dict:
    """A normal chat reply. Usage is zero, because no provider was called."""
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": hit.model,
        "choices": [{"index": 0, "message": hit.reply, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }
