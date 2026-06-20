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
) -> list[dict]:
    """
    Drop oldest message pairs until the history fits within the token budget.
    Always preserves at least the final user message.
    """
    while len(messages) > 1:
        tokens = await count_tokens(messages, system)
        if tokens <= budget:
            break
        messages = messages[2:] if len(messages) >= 2 else messages[1:]
    return messages


async def stream_completion(
    messages: list[dict],
    system: str = SYSTEM_PROMPT,
    model: str = MODEL,
    max_tokens: int = MAX_TOKENS,
) -> AsyncGenerator[str, None]:
    """
    Yield text tokens from the Anthropic streaming API.
    Retries on RateLimitError and 529 overload with exponential backoff.
    Records latency, token usage, and error counts via observability module.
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

                # Collect token usage from the completed stream
                try:
                    final = await stream.get_final_message()
                    in_tok = final.usage.input_tokens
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
                except Exception:
                    _logger.warning("llm_usage_unavailable", extra={"fields": {
                        "latency_ms": round(elapsed * 1000, 2),
                    }})

            obs.increment("llm_calls_total")
            return

        except anthropic.RateLimitError as e:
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