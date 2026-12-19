"""Monitoring endpoints, read by the watcher every few seconds.

GET /metrics  -> the app's numbers right now
GET /health   -> can the app do its job? each part (DB, later Redis) checked

Note: the older /utils/health-check/ is kept unchanged. It only answers "is
the process running?" (used by Docker and CI). /health answers "are the
parts the app needs actually working?".

No login is required: the watcher is a plain script, and these answers hold
no private data, only counts and timings. A real production app would expose
them only on an internal network or protect them.

These paths are on the middleware's skip list (app/core/observability.py),
so the watcher calling them every 10 s does not inflate the request numbers.
"""

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Response
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from app.core import cache
from app.core.config import settings
from app.core.db import engine
from app.core.observability import PROCESS_STARTED_AT, tally
from app.models import CheckResult, HealthPublic, MetricsPublic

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


# ---------------------------------------------------------------------------
# GET /health
# ---------------------------------------------------------------------------

health_logger = logging.getLogger("app.health")

# Each check gets at most this long. If the DB hangs, /health must not hang
# too: the watcher asks every 10 s and needs a quick answer.
CHECK_TIMEOUT_SECONDS = 2.0

# The health check has its OWN tiny database connection, not the app's shared
# pool. If every pooled connection is stuck (the pool_exhaustion fault),
# /health still answers at once, and can tell "the DB itself is fine, the
# pool is the problem". NullPool = open a fresh connection each time, then
# close it. connect_timeout / statement_timeout keep each attempt short.
_health_engine = create_engine(
    str(settings.DATABASE_URL),
    poolclass=NullPool,
    connect_args={
        "connect_timeout": int(CHECK_TIMEOUT_SECONDS),
        "options": f"-c statement_timeout={int(CHECK_TIMEOUT_SECONDS * 1000)}",
    },
)


def check_db() -> None:
    """Raise if the database can't answer a trivial query."""
    with _health_engine.connect() as conn:
        conn.execute(text("SELECT 1"))


@dataclass(frozen=True)
class HealthCheck:
    name: str
    critical: bool  # critical down -> "down"; non-critical down -> "degraded"
    run: Callable[[], None]  # returns normally if OK, raises if not


def check_redis() -> None:
    """Raise if the cache does not answer PING (1 s socket timeout)."""
    cache.ping()


# The parts we check. The database is critical (nothing works without it);
# Redis is only a cache, so losing it makes the app "degraded", not "down".
HEALTH_CHECKS: list[HealthCheck] = [
    HealthCheck(name="db", critical=True, run=check_db),
    HealthCheck(name="redis", critical=False, run=check_redis),
]

# Checks run in background threads so one slow check can be cut off.
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="health")


def short_error(exc: BaseException, limit: int = 200) -> str:
    """'OperationalError: connection refused' - type + first line, capped."""
    first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    message = (
        f"{type(exc).__name__}: {first_line}" if first_line else type(exc).__name__
    )
    return message[:limit]


def run_check(check: HealthCheck, timeout: float) -> CheckResult:
    start = time.perf_counter()
    future = _executor.submit(check.run)
    try:
        future.result(timeout=timeout)
        status: Literal["ok", "down"] = "ok"
        error = None
    except FutureTimeout:
        status, error = "down", f"timeout after {timeout:g}s"
    except Exception as exc:
        status, error = "down", short_error(exc)
    latency_ms = round((time.perf_counter() - start) * 1000, 1)
    return CheckResult(status=status, latency_ms=latency_ms, error=error)


def overall_status(
    checks: list[HealthCheck], results: dict[str, CheckResult]
) -> Literal["ok", "degraded", "down"]:
    failed = [c for c in checks if results[c.name].status == "down"]
    if any(c.critical for c in failed):
        return "down"
    if failed:
        return "degraded"
    return "ok"


# Log only when the overall status CHANGES (ok -> down, down -> ok), not on
# every poll; a 10-minute outage would otherwise write 60 identical lines.
_last_status: str | None = None
_status_lock = threading.Lock()


def log_if_changed(status: str, results: dict[str, CheckResult]) -> bool:
    global _last_status
    with _status_lock:
        previous = _last_status
        _last_status = status
    # First check after start: only worth a line if something is wrong.
    if status == previous or (previous is None and status == "ok"):
        return False
    problems = ", ".join(
        f"{name}: {r.error}" for name, r in results.items() if r.status == "down"
    )
    level = logging.INFO if status == "ok" else logging.WARNING
    health_logger.log(
        level,
        f"health changed: {previous or 'unknown'} -> {status}"
        + (f" ({problems})" if problems else ""),
    )
    return True


@router.get("/health", response_model=HealthPublic)
def read_health(response: Response) -> HealthPublic:
    checks = HEALTH_CHECKS
    timeout = CHECK_TIMEOUT_SECONDS
    results = {check.name: run_check(check, timeout) for check in checks}
    status = overall_status(checks, results)
    log_if_changed(status, results)
    # 503 "service unavailable" lets tools that only read the HTTP code
    # (Docker, load balancers) understand the app can't work right now.
    if status == "down":
        response.status_code = 503
    return HealthPublic(status=status, checked_at=datetime.now(UTC), checks=results)
