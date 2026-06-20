"""
Basic observability: structured JSON logging + in-memory metrics.

Logging  — every log line is a JSON object with timestamp, level, logger name,
           correlation request_id (set by middleware), and any extra fields.
Metrics  — counters and latency histograms kept in-process; exposed via /metrics.
           No external agent required for an MVP.
"""

import json
import logging
import sys
import time
from collections import defaultdict
from contextvars import ContextVar
from typing import Any

# ---------------------------------------------------------------------------
# Correlation ID — set once per request in middleware, readable anywhere
# ---------------------------------------------------------------------------

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

# ---------------------------------------------------------------------------
# JSON formatter
# ---------------------------------------------------------------------------

class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        doc: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "request_id": request_id_var.get(),
            "msg": record.getMessage(),
        }
        # Merge structured fields passed as extra={"fields": {...}}
        if hasattr(record, "fields"):
            doc.update(record.fields)
        if record.exc_info:
            doc["exc"] = self.formatException(record.exc_info)
        return json.dumps(doc)


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    # Suppress noisy third-party loggers
    logging.getLogger("uvicorn.access").propagate = False
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("anthropic").setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


# ---------------------------------------------------------------------------
# In-memory metrics store
# ---------------------------------------------------------------------------

_counters: dict[str, int] = defaultdict(int)
_latency_samples: dict[str, list[float]] = defaultdict(list)
_MAX_SAMPLES = 1000  # rolling window per metric


def increment(metric: str, value: int = 1) -> None:
    _counters[metric] += value


def record_latency(metric: str, seconds: float) -> None:
    buf = _latency_samples[metric]
    buf.append(seconds)
    if len(buf) > _MAX_SAMPLES:
        _latency_samples[metric] = buf[-_MAX_SAMPLES:]


def _pct(samples: list[float], p: float) -> float:
    """Return the p-th percentile in milliseconds."""
    idx = max(0, int(len(samples) * p) - 1)
    return round(sorted(samples)[idx] * 1000, 2)


def get_metrics() -> dict[str, Any]:
    result: dict[str, Any] = dict(_counters)
    for name, samples in _latency_samples.items():
        if not samples:
            continue
        result[f"{name}_p50_ms"] = _pct(samples, 0.50)
        result[f"{name}_p95_ms"] = _pct(samples, 0.95)
        result[f"{name}_p99_ms"] = _pct(samples, 0.99)
        result[f"{name}_count"] = len(samples)
    result["_collected_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    return result
