"""
Unified session persistence: Redis (sliding context window)
+ PostgreSQL (full history, survives restarts).

Redis      → trimmed context window the LLM sees; expires after SESSION_TTL
PostgreSQL → complete record used for /history and cold-start hydration
"""

import asyncio
import json
import os

from redis.asyncio import Redis
from redis.asyncio import from_url as _from_url

from db import get_history, save_message

_HYDRATE_LIMIT = 20
SESSION_TTL = int(os.getenv("SESSION_TTL_SECONDS", "3600"))  # 1 hour idle expiry

_redis: Redis | None = None

# Per-session locks — prevent concurrent read-modify-write races on the Redis
# context window within a single process. One Lock is created lazily per
# session_id and reused for its lifetime. Dict assignment is GIL-atomic so
# the check-then-set below is safe in asyncio's single-threaded event loop.
_session_locks: dict[str, asyncio.Lock] = {}


def _get_lock(session_id: str) -> asyncio.Lock:
    if session_id not in _session_locks:
        _session_locks[session_id] = asyncio.Lock()
    return _session_locks[session_id]


async def init_store(redis_url: str) -> None:
    global _redis
    _redis = await _from_url(redis_url, decode_responses=True)


async def close_store() -> None:
    global _redis
    if _redis:
        await _redis.aclose()
        _redis = None


def _r() -> Redis:
    if _redis is None:
        raise RuntimeError("Redis not initialised — call init_store() first")
    return _redis


def _key(session_id: str) -> str:
    return f"session:{session_id}"


async def new_session(session_id: str) -> None:
    """Register a brand-new empty session in Redis."""
    await _r().set(_key(session_id), json.dumps([]), ex=SESSION_TTL)


async def get_messages(session_id: str) -> list[dict]:
    """
    Return the context window from Redis.
    If the key is absent (new worker, Redis restart), hydrates from PostgreSQL.
    """
    raw = await _r().get(_key(session_id))
    if raw is not None:
        await _r().expire(_key(session_id), SESSION_TTL)  # refresh TTL on access
        return json.loads(raw)

    # Cold-start: load recent history from Postgres
    rows = await get_history(session_id)
    messages = [{"role": r["role"], "content": r["content"]} for r in rows[-_HYDRATE_LIMIT:]]
    while messages and messages[0]["role"] != "user":
        messages = messages[1:]
    await _r().set(_key(session_id), json.dumps(messages), ex=SESSION_TTL)
    return messages


async def add_message(session_id: str, role: str, content: str) -> None:
    """Write a message to both Redis and PostgreSQL."""
    async with _get_lock(session_id):                               # ← CHANGE: lock guards read-modify-write
        messages = await get_messages(session_id)
        messages.append({"role": role, "content": content})
        await _r().set(_key(session_id), json.dumps(messages), ex=SESSION_TTL)
    await save_message(session_id, role, content)                   # outside lock — Postgres INSERT is independent


async def update_context_window(session_id: str, messages: list[dict]) -> None:
    """Replace the Redis window with a trimmed list (PostgreSQL untouched)."""
    async with _get_lock(session_id):                               # ← CHANGE: lock prevents trim overwriting a concurrent add
        await _r().set(_key(session_id), json.dumps(messages), ex=SESSION_TTL)
