import os

import asyncpg
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://chatai:chatai@localhost:5432/chatai")

_pool: asyncpg.Pool | None = None


async def init_db() -> None:
    global _pool
    _pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10)
    async with _pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id        SERIAL PRIMARY KEY,
                session_id TEXT NOT NULL,
                role       TEXT NOT NULL,
                content    TEXT NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_messages_session
            ON messages (session_id, id)
        """)


async def close_db() -> None:
    global _pool
    if _pool:
        await _pool.close()
        _pool = None


def _get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("Database pool not initialised — call init_db() first")
    return _pool


async def save_message(session_id: str, role: str, content: str) -> None:
    await _get_pool().execute(
        "INSERT INTO messages (session_id, role, content) VALUES ($1, $2, $3)",
        session_id, role, content,
    )


async def get_history(session_id: str, limit: int | None = None) -> list[dict]:
    """
    Fetch messages for a session in chronological order.
    When limit is set, returns only the most recent `limit` rows — the LIMIT
    is pushed into SQL so Postgres never materialises the full table scan.
    """
    if limit is not None:
        # Subquery selects the last `limit` rows newest-first, outer query
        # re-sorts them into chronological order.
        rows = await _get_pool().fetch(
            "SELECT role, content, created_at "
            "FROM (SELECT id, role, content, created_at FROM messages "
            "      WHERE session_id = $1 ORDER BY id DESC LIMIT $2) sub "
            "ORDER BY id ASC",
            session_id, limit,
        )
    else:
        rows = await _get_pool().fetch(
            "SELECT role, content, created_at FROM messages "
            "WHERE session_id = $1 ORDER BY id ASC",
            session_id,
        )
    return [
        {
            "role": r["role"],
            "content": r["content"],
            "created_at": r["created_at"].isoformat(),
        }
        for r in rows
    ]
