import asyncio
import os
import time
from collections.abc import AsyncGenerator

import anthropic
from dotenv import load_dotenv

import observability as obs

load_dotenv()

MODEL = os.getenv("LLM_MODEL", "claude-opus-4-8")
SYSTEM_PROMPT = os.getenv("SYSTEM_PROMPT", "You are a helpful assistant.")
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "1024"))
CONTEXT_TOKEN_BUDGET = int(os.getenv("CONTEXT_TOKEN_BUDGET", "8000"))

_MAX_RETRIES = 3
_BASE_BACKOFF = 1.0

# Skip the count_tokens API call when the cached count is this far below the
# budget — provides headroom for the new user message that was just appended.
_SKIP_FACTOR = 0.85

_client: anthropic.AsyncAnthropic | None = None
_logger = obs.get_logger("llm")


def get_client() -> anthropic.AsyncAnthropic:
    global _client
    if _client is None:
        api_key = os.getenv("ANTHROPIC_API_KEY", "")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set")
        _client = anthropic.AsyncAnthropic(api_key=api_key)
    return _client


async def count_tokens(messages: list[dict], system: str = SYSTEM_PROMPT) -> int:
    response = await get_client().messages.count_tokens(
        model=MODEL,
        system=system,
        messages=messages,
    )
    return response.input_tokens


async def trim_to_budget(
    messages: list[dict],
    system: str = SYSTEM_PROMPT,
    budget: int = CONTEXT_TOKEN_BUDGET,
    cached_count: int | None = None,
) -> tuple[list[dict], int]:
    """
    Drop oldest message pairs until the history fits within the token budget.
    Always preserves at least the final user message.

    Returns (trimmed_messages, actual_token_count).

    Makes at most 2 count_tokens API calls regardless of history length:
    - Call 1: establish actual count (skipped entirely if cached_count is well
      below the budget — see _SKIP_FACTOR).
    - Call 2: verify after a single batch drop (skipped if call 1 was already
      under budget).
    A rare safety-net loop handles the case where the per-message token
    estimate was significantly off, but this almost never fires in practice.
    """
    if not messages:
        return [], 0

    # Fast path: the cached count from the previous completed turn is well under
    # the budget, so even after adding a new user message we're very likely fine.
    if cached_count is not None and cached_count < budget * _SKIP_FACTOR:
        return messages, cached_count

    # --- API call 1: get the exact current token count ---
    actual = await count_tokens(messages, system)
    if actual <= budget:
        return messages, actual

    # Batch drop: estimate how many messages to remove in one shot.
    # Overshoot by 10 % so we don't need a third API call.
    per_msg   = actual / len(messages)
    excess    = actual - budget
    drop      = max(2, round((excess / per_msg) * 1.1))
    drop     += drop % 2           # keep user/assistant pairs aligned
    drop      = min(drop, len(messages) - 1)

    messages  = messages[drop:]
    while messages and messages[0]["role"] != "user":
        messages = messages[1:]

    if not messages:
        return [], 0

    # --- API call 2: verify the batch drop was enough ---
    actual = await count_tokens(messages, system)

    # Safety net: if the estimate was way off, shed one pair at a time.
    # In practice this loop never runs because of the 10 % overshoot above.
    while len(messages) > 1 and actual > budget:
        messages = messages[2:]
        while messages and messages[0]["role"] != "user":
            messages = messages[1:]
        actual = await count_tokens(messages, system) if messages else 0

    return messages, actual


async def stream_completion(
    messages: list[dict],
    system: str = SYSTEM_PROMPT,
    model: str = MODEL,
    max_tokens: int = MAX_TOKENS,
    usage_out: dict | None = None,
) -> AsyncGenerator[str, None]:
    """
    Yield text tokens from the Anthropic streaming API.
    Retries on RateLimitError and 529 overload with exponential backoff.
    Records latency, token usage, and error counts via observability module.

    If usage_out is provided, it is populated with 'input_tokens' and
    'output_tokens' after the stream completes — callers can use this to
    update the cached token count without an extra API round-trip.
    """
    client = get_client()

    for attempt in range(_MAX_RETRIES):
        try:
            t0 = time.perf_counter()
            async with client.messages.stream(
                model=model,
                max_tokens=max_tokens,
                system=system,
                messages=messages,
                thinking={"type": "adaptive"},
            ) as stream:
                async for text in stream.text_stream:
                    yield text

                elapsed = time.perf_counter() - t0
                obs.record_latency("llm_stream_latency_seconds", elapsed)

                try:
                    final   = await stream.get_final_message()
                    in_tok  = final.usage.input_tokens
                    out_tok = final.usage.output_tokens
                    obs.increment("llm_tokens_input_total", in_tok)
                    obs.increment("llm_tokens_output_total", out_tok)
                    _logger.info("llm_stream_complete", extra={"fields": {
                        "model": model,
                        "attempt": attempt + 1,
                        "input_tokens": in_tok,
                        "output_tokens": out_tok,
                        "latency_ms": round(elapsed * 1000, 2),
                    }})
                    if usage_out is not None:
                        usage_out["input_tokens"]  = in_tok
                        usage_out["output_tokens"] = out_tok
                except Exception:
                    _logger.warning("llm_usage_unavailable", extra={"fields": {
                        "latency_ms": round(elapsed * 1000, 2),
                    }})

            obs.increment("llm_calls_total")
            return

        except anthropic.RateLimitError:
            obs.increment("llm_errors_total")
            _logger.warning("llm_rate_limited", extra={"fields": {"attempt": attempt + 1}})
            if attempt < _MAX_RETRIES - 1:
                await asyncio.sleep(_BASE_BACKOFF * (2**attempt))
            else:
                raise

        except anthropic.InternalServerError as e:
            obs.increment("llm_errors_total")
            _logger.warning("llm_internal_error", extra={"fields": {
                "attempt": attempt + 1,
                "status": getattr(e, "status_code", None),
            }})
            if attempt < _MAX_RETRIES - 1:
                await asyncio.sleep(_BASE_BACKOFF * (2**attempt))
            else:
                raise

        except anthropic.APIStatusError as e:
            if e.status_code == 529 and attempt < _MAX_RETRIES - 1:
                obs.increment("llm_errors_total")
                _logger.warning("llm_overloaded", extra={"fields": {"attempt": attempt + 1}})
                await asyncio.sleep(_BASE_BACKOFF * (2**attempt))
            else:
                obs.increment("llm_errors_total")
                raise
