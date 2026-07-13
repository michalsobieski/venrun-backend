"""Minimal forward-only migration runner: applies db/migrations/*.sql in
lexical order, tracking applied files in schema_migrations.

Usage: TERRITORY_DATABASE_URL=postgres://... python db/migrate.py
"""
import asyncio
import pathlib
import sys

import asyncpg

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app.settings import settings  # noqa: E402

MIGRATIONS = pathlib.Path(__file__).parent / "migrations"


async def main() -> None:
    conn = await asyncpg.connect(settings.database_url)
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (filename text PRIMARY KEY, applied_at timestamptz DEFAULT now())"
    )
    applied = {r["filename"] for r in await conn.fetch("SELECT filename FROM schema_migrations")}
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name in applied:
            continue
        print(f"applying {path.name} ...")
        async with conn.transaction():
            await conn.execute(path.read_text())
            await conn.execute("INSERT INTO schema_migrations (filename) VALUES ($1)", path.name)
    await conn.close()
    print("migrations up to date")


if __name__ == "__main__":
    asyncio.run(main())
