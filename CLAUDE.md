# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

ChatAI MVP is a streaming chatbot with a **FastAPI backend** and a **Next.js 16 / React 19 frontend**. The backend proxies conversation turns to the Anthropic API using SSE (Server-Sent Events) and maintains session state in Redis + PostgreSQL.

## Running the Project

### 1. Start infrastructure (Postgres + Redis)
```bash
docker compose up -d
```

### 2. Backend
```bash
cd backend
source ../env/bin/activate       # or create: python -m venv ../env && pip install -r requirements.txt
cp .env.example .env              # then add ANTHROPIC_API_KEY
uvicorn main:app --reload         # dev server on :8000
```

### 3. Frontend
```bash
cd frontend
npm install
npm run dev                       # dev server on :3000
npm run build && npm start        # production
npm run lint                      # eslint
```

There are no backend tests currently. No test runner is configured.

## Architecture

### Data flow for a chat turn

```
ChatInput (user types)
  → useChat.sendMessage()                 # frontend/app/hooks/useChat.ts
  → POST /chat/stream (FastAPI)           # backend/main.py
      → guardrail.is_blocked()            # backend/guardrail.py
      → store.add_message("user", ...)    # Redis + Postgres
      → store.get_messages()              # read context window from Redis
      → llm.trim_to_budget()             # drop oldest pairs via Anthropic count_tokens API
      → store.update_context_window()    # write trimmed list back to Redis
      → llm.stream_completion()          # Anthropic streaming API
      → SSE: "data: <token>\n\n" ...
      → SSE: "data: [DONE]\n\n"
      → store.add_message("assistant", ...) # in finally block
  → TextDecoder → setMessages() updates  # frontend streams tokens into UI
```

### Two-store session design

- **Redis** (`store.py`) — sliding context window the LLM actually sees; expires after `SESSION_TTL_SECONDS`. Key: `session:<id>`.
- **PostgreSQL** (`db.py`) — full durable history for `/history/{session_id}` and cold-start hydration when Redis misses.

On Redis cache miss, `get_messages()` hydrates from Postgres (last 20 messages) and repopulates Redis. The user-first invariant (Anthropic rejects assistant-first message arrays) is enforced in two places: cold-start hydration in `store.py:76` and the fallback slice in `main.py:124`.

### SSE newline encoding

LLM tokens containing `\n` are escaped to `\\n` in the backend (`main.py:138`) and unescaped on the frontend (`useChat.ts:71`). This is required to keep each SSE frame on a single line.

### Observability

`observability.py` provides structured JSON logging (all log lines are JSON objects with `ts`, `level`, `logger`, `request_id`, `msg`) and in-process counters/latency histograms. `request_id` is threaded via a `ContextVar` set in `tracing_middleware`. Metrics are exposed at `GET /metrics`. **These are process-local** — with multiple uvicorn workers, each worker reports only its own share.

### Session lifecycle

Session IDs are UUIDs generated on the frontend and stored in `localStorage` (`frontend/app/lib/session.ts`). `POST /session` registers an empty Redis key. The frontend does **not** clear the backend session when the "Clear" button is clicked — `clearMessages()` in `useChat.ts` only empties the React state.

## Key Environment Variables

All variables are in `backend/.env` (copy from `.env.example`):

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | — | Required |
| `LLM_MODEL` | `claude-opus-4-8` | Anthropic model |
| `MAX_TOKENS` | `1024` | Max output tokens per turn |
| `CONTEXT_TOKEN_BUDGET` | `8000` | Token budget before trimming oldest messages |
| `SESSION_TTL_SECONDS` | `3600` | Redis key TTL |
| `DATABASE_URL` | `postgresql://chatai:chatai@localhost:5432/chatai` | asyncpg pool |
| `REDIS_URL` | `redis://localhost:6379` | redis-py async |
| `ALLOWED_ORIGINS` | `http://localhost:3000` | CORS |

## Known Architectural Limitations

1. **Cross-process lock gap** — `asyncio.Lock` in `store.py` is per-process. With `--workers N`, concurrent requests for the same session on different workers race on Redis. A Redis distributed lock (e.g. `SET NX`) is needed for multi-worker deployments.

2. **Stale-snapshot race** — `trim_to_budget` runs without holding the session lock (100–500 ms gap between `get_messages` and `update_context_window` in `main.py`). A concurrent `add_message` during that window gets overwritten.

3. **`trim_to_budget` makes O(N) API calls** — one `count_tokens` HTTP call per trim iteration. On long histories this adds seconds of latency before the first token streams.

4. **`get_history` has no LIMIT** — cold-start hydration and `GET /history` fetch all rows from Postgres before slicing/returning. Large sessions cause memory and latency spikes.
