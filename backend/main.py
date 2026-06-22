import os
import time
import uuid
from contextlib import asynccontextmanager

import anthropic
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import guardrail
import llm
import observability as obs
import store
from db import close_db, get_history, init_db

load_dotenv()

ALLOWED_ORIGINS = os.getenv("ALLOWED_ORIGINS", "http://localhost:3000").split(",")


_logger = obs.get_logger("main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    obs.setup_logging(os.getenv("LOG_LEVEL", "INFO"))
    await init_db()
    await store.init_store(os.getenv("REDIS_URL", "redis://localhost:6379"))
    _logger.info("startup_complete")
    yield
    await store.close_store()
    await close_db()
    _logger.info("shutdown")


app = FastAPI(title="ChatAI Backend", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Request tracing middleware
# ---------------------------------------------------------------------------

@app.middleware("http")
async def tracing_middleware(request: Request, call_next):
    req_id = request.headers.get("x-request-id", str(uuid.uuid4()))
    obs.request_id_var.set(req_id)
    obs.increment("http_requests_total")

    t0 = time.perf_counter()
    response = await call_next(request)
    elapsed = time.perf_counter() - t0

    obs.record_latency("http_request_latency_seconds", elapsed)
    obs.increment(f"http_{response.status_code // 100}xx_total")

    _logger.info("http_request", extra={"fields": {
        "method": request.method,
        "path": request.url.path,
        "status": response.status_code,
        "latency_ms": round(elapsed * 1000, 2),
    }})

    response.headers["x-request-id"] = req_id
    return response


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    session_id: str
    message: str


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/metrics")
async def metrics():
    return obs.get_metrics()


@app.post("/session")
async def create_session():
    session_id = str(uuid.uuid4())
    await store.new_session(session_id)
    _logger.info("session_created", extra={"fields": {"session_id": session_id}})
    return {"session_id": session_id}


@app.post("/chat/stream")
async def chat_stream(req: ChatRequest):
    if guardrail.is_blocked(req.message):
        obs.increment("guardrail_blocks_total")
        _logger.warning("guardrail_blocked", extra={"fields": {
            "session_id": req.session_id,
        }})
        raise HTTPException(status_code=400, detail="Message blocked by content policy.")

    # Read cached token count from the previous turn before mutating the window.
    # trim_to_budget uses this to skip the count_tokens API call when the context
    # is comfortably under the budget.
    cached_count = await store.get_token_count(req.session_id)
    
    await store.add_message(req.session_id, "user", req.message)

    messages = await store.get_messages(req.session_id)
    token_count: int | None = None
    try:
        messages, token_count = await llm.trim_to_budget(messages, cached_count=cached_count)
    except Exception:
        messages = messages[-20:]
        while messages and messages[0]["role"] != "user":
            messages = messages[1:]

    await store.update_context_window(req.session_id, messages, token_count=token_count)

    _logger.info("chat_request", extra={"fields": {
        "session_id": req.session_id,
        "context_turns": len(messages) // 2,
    }})

    async def event_stream():
        chunks: list[str] = []
        usage_out: dict = {}
        try:
            async for text in llm.stream_completion(messages, usage_out=usage_out):
                chunks.append(text)
                yield f"data: {text.replace(chr(10), '\\n')}\n\n"
        except anthropic.RateLimitError:
            obs.increment("chat_errors_total")
            yield "data: [ERROR] Rate limit reached — please try again in a moment.\n\n"
        except anthropic.APIError as e:
            obs.increment("chat_errors_total")
            _logger.error("chat_llm_error", extra={"fields": {
                "session_id": req.session_id,
                "error": str(e),
            }})
            yield f"data: [ERROR] LLM error: {e.message}\n\n"
        finally:
            response = "".join(chunks)
            if response:
                try:
                    await store.add_message(req.session_id, "assistant", response)
                    # Persist the exact input-token count reported by the API so
                    # the next turn can skip its count_tokens call when possible.
                    if "input_tokens" in usage_out:
                        await store.set_token_count(req.session_id, usage_out["input_tokens"])
                except Exception:
                    _logger.error("assistant_save_failed", extra={"fields": {
                        "session_id": req.session_id,
                    }})
            yield "data: [DONE]\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@app.get("/history/{session_id}")
async def history(
    session_id: str,
    limit: int = Query(default=100, ge=1, le=1000),
):
    rows = await get_history(session_id, limit=limit)
    return {"session_id": session_id, "messages": rows}
