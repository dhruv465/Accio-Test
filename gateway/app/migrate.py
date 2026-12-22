"""Applies new files from db/migrations in name order. Run with: python -m app.migrate"""

import asyncio
import os
from pathlib import Path

import asyncpg


async def migrate(database_url: str, folder: Path) -> list[str]:
    conn = await asyncpg.connect(database_url)
    applied = []
    try:
        await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY)")
        done = {r["name"] for r in await conn.fetch("SELECT name FROM schema_migrations")}
        for path in sorted(folder.glob("*.sql")):
            if path.name in done:
                continue
            async with conn.transaction():
                await conn.execute(path.read_text())
                await conn.execute("INSERT INTO schema_migrations VALUES ($1)", path.name)
            applied.append(path.name)
    finally:
        await conn.close()
    return applied


if __name__ == "__main__":
    names = asyncio.run(migrate(os.environ["DATABASE_URL"], Path(os.environ["MIGRATIONS_DIR"])))
    print("applied:", ", ".join(names) or "nothing new")
