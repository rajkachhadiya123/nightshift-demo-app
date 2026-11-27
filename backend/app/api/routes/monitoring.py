"""Monitoring endpoints, read by the watcher every few seconds.

GET /metrics  -> the app's numbers right now (this file)
GET /health   -> is each part (DB, Redis) alive? (added in a later step)

No login is required: the watcher is a plain script, and these answers hold
no private data, only counts and timings. A real production app would expose
them only on an internal network or protect them.

These paths are on the middleware's skip list (app/core/observability.py),
so the watcher calling them every 10 s does not inflate the request numbers.
"""

import time
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter

from app.core.config import settings
from app.core.db import engine
from app.core.observability import PROCESS_STARTED_AT, tally
from app.models import MetricsPublic

router = APIRouter(tags=["monitoring"])


def read_memory_mb(status_file: Path = Path("/proc/self/status")) -> float | None:
    """Memory this process is using (resident set size), in MB.

    Linux keeps it in /proc/self/status as a line like "VmRSS:   77496 kB".
    Returns None where that file does not exist (e.g. not on Linux).
    """
    try:
        for line in status_file.read_text().splitlines():
            if line.startswith("VmRSS:"):
                kb = int(line.split()[1])
                return round(kb / 1024, 1)
    except OSError, ValueError, IndexError:  # Python 3.14 form of (A, B, C)
        return None
    return None


def db_connections_in_use() -> int:
    """Connections currently borrowed from the pool by running requests."""
    checkedout = getattr(engine.pool, "checkedout", None)
    return int(checkedout()) if callable(checkedout) else 0


@router.get("/metrics", response_model=MetricsPublic)
def read_metrics() -> MetricsPublic:
    snap = tally.snapshot()
    return MetricsPublic(
        generated_at=datetime.now(UTC),
        window_seconds=settings.METRICS_WINDOW_SECONDS,
        requests_per_min=snap.requests_per_min,
        error_count=snap.error_count,
        error_rate=snap.error_rate,
        p95_latency_ms=snap.p95_latency_ms,
        db_connections=db_connections_in_use(),
        db_pool_max=settings.DB_POOL_SIZE + settings.DB_MAX_OVERFLOW,
        memory_mb=read_memory_mb(),
        uptime_seconds=int(time.monotonic() - PROCESS_STARTED_AT),
    )
