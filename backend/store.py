"""
Unified session persistence: Redis (sliding context window)
+ PostgreSQL (full history, survives restarts).

Redis      → trimmed context window the LLM sees; expires after SESSION_TTL
PostgreSQL → complete record used for /history and cold-start hydration
"""

import contextlib
import json
import os
import uuid

from redis.asyncio import Redis
from redis.asyncio import from_url as _from_url

from db import get_history, save_message

_HYDRATE_LIMIT = 20
SESSION_TTL = int(os.getenv("SESSION_TTL_SECONDS", "3600"))

# Distributed lock settings
_LOCK_TTL_MS = 5_000        # auto-expire a held lock after 5 s (protects against worker crash)
_LOCK_POLL_S  = 0.02        # 20 ms between acquisition attempts

# Atomically release the lock only if we still own it.
_UNLOCK_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""

_redis: Redis | None = None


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


def _lock_key(session_id: str) -> str:
    return f"lock:{session_id}"


def _token_key(session_id: str) -> str:
    return f"session:{session_id}:tokens"


@contextlib.asynccontextmanager
async def _distributed_lock(session_id: str):
    """
    Cross-process distributed lock backed by Redis SET NX.
    Safe across multiple uvicorn workers — unlike asyncio.Lock which is
    per-process only.  The Lua compare-and-delete release ensures a timed-out
    lock (crashed worker) is never accidentally released by a different owner.
    """
    import asyncio

    lkey  = _lock_key(session_id)
    token = str(uuid.uuid4())
    r     = _r()
    loop  = asyncio.get_running_loop()

    deadline  = loop.time() + _LOCK_TTL_MS / 1000
    acquired  = False
    while loop.time() < deadline:
        acquired = await r.set(lkey, token, nx=True, px=_LOCK_TTL_MS)
        if acquired:
            break
        await asyncio.sleep(_LOCK_POLL_S)

    if not acquired:
        raise TimeoutError(f"Could not acquire distributed lock for session {session_id}")

    try:
        yield
    finally:
        await r.eval(_UNLOCK_SCRIPT, 1, lkey, token)


async def new_session(session_id: str) -> None:
    """Register a brand-new empty session in Redis."""
    await _r().set(_key(session_id), json.dumps([]), ex=SESSION_TTL)


async def get_messages(session_id: str) -> list[dict]:
    """
    Return the context window from Redis.
    On cache miss, hydrates from PostgreSQL (bounded to _HYDRATE_LIMIT rows).
    """
    raw = await _r().get(_key(session_id))
    if raw is not None:
        await _r().expire(_key(session_id), SESSION_TTL)
        return json.loads(raw)

    # Cold-start: load recent history from Postgres (LIMIT pushed to SQL)
    rows = await get_history(session_id, limit=_HYDRATE_LIMIT)
    messages = [{"role": r["role"], "content": r["content"]} for r in rows]
    while messages and messages[0]["role"] != "user":
        messages = messages[1:]
    await _r().set(_key(session_id), json.dumps(messages), ex=SESSION_TTL)
    return messages


async def add_message(session_id: str, role: str, content: str) -> None:
    """Write a message to both Redis and PostgreSQL."""
    async with _distributed_lock(session_id):
        messages = await get_messages(session_id)
        messages.append({"role": role, "content": content})
        # Invalidate the cached token count — it's now stale.
        pipe = _r().pipeline()
        pipe.set(_key(session_id), json.dumps(messages), ex=SESSION_TTL)
        pipe.delete(_token_key(session_id))
        await pipe.execute()
    await save_message(session_id, role, content)  # outside lock — independent


async def update_context_window(
    session_id: str,
    messages: list[dict],
    token_count: int | None = None,
) -> None:
    """Replace the Redis window with a trimmed list (PostgreSQL untouched).
    Optionally caches the token count so the next turn can skip a count_tokens call."""
    async with _distributed_lock(session_id):
        pipe = _r().pipeline()
        pipe.set(_key(session_id), json.dumps(messages), ex=SESSION_TTL)
        if token_count is not None:
            pipe.set(_token_key(session_id), token_count, ex=SESSION_TTL)
        await pipe.execute()


async def get_token_count(session_id: str) -> int | None:
    """Return the cached input-token count from the last completed turn, or None."""
    val = await _r().get(_token_key(session_id))
    return int(val) if val is not None else None


async def set_token_count(session_id: str, count: int) -> None:
    """Persist the token count reported by the Anthropic API after a completed turn."""
    await _r().set(_token_key(session_id), count, ex=SESSION_TTL)
