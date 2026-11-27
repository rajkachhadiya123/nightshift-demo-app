"""Request observation: the scoreboard behind /metrics, and the middleware
that feeds it.

Part 1 - RequestTally (the scoreboard)
--------------------------------------
In-memory request tally.

Every finished request is recorded as (time, status_code, duration_ms).
When someone asks for a snapshot, entries older than the window (default 60 s)
are dropped and three numbers are calculated from what is left:

    requests_per_min  how many requests per minute
    error_rate        fraction that failed with a 5xx (0.2 = 20%)
    p95_latency_ms    95% of requests were faster than this

Example: 10 requests in the last minute, two of them 500s, slowest 900 ms
    -> requests_per_min=10, error_rate=0.2, p95_latency_ms=900

Notes:
  - Only 5xx count as errors. 4xx (404, wrong password, forbidden) are user
    mistakes; the app itself worked correctly.
  - One tally per process. The dev server runs one process, so the numbers are
    complete. With several workers (e.g. `fastapi run --workers 4`) each would
    see only its own share of the traffic.

Part 2 - the request middleware (the guard at the door)
-------------------------------------------------------
See install_request_observer() at the bottom of this file.
"""

import logging
import math
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import FastAPI, Request, Response

from app.core.config import settings

# When this process started (monotonic clock: not affected by clock changes).
# Used for uptime_seconds in /metrics.
PROCESS_STARTED_AT = time.monotonic()


@dataclass(frozen=True)
class TallySnapshot:
    requests_per_min: float
    error_count: int
    error_rate: float
    p95_latency_ms: float


def is_error(status_code: int) -> bool:
    """A request counts as an error only if the server failed (5xx)."""
    return status_code >= 500


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile: the smallest value that pct% of values are <=.

    percentile([10, 20, 30, 40], 95) -> 40
    Returns 0.0 for an empty list.
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = math.ceil(pct / 100 * len(ordered))  # 1-based position
    return ordered[max(rank, 1) - 1]


class RequestTally:
    def __init__(self, window_seconds: float = 60, max_samples: int = 100_000) -> None:
        self.window_seconds = window_seconds
        # deque with maxlen: when full, adding a new entry silently drops the
        # OLDEST one, so memory can never grow past max_samples.
        self._samples: deque[tuple[float, int, float]] = deque(maxlen=max_samples)
        # Several requests can finish at the same moment (the app serves sync
        # routes from a thread pool). The lock lets only one thread touch the
        # deque at a time, so no entry is lost or half-written.
        self._lock = threading.Lock()

    def record(
        self, status_code: int, duration_ms: float, now: float | None = None
    ) -> None:
        """Add one finished request. `now` is only passed by tests."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._samples.append((ts, status_code, duration_ms))

    def snapshot(self, now: float | None = None) -> TallySnapshot:
        """Drop entries older than the window, then calculate the numbers."""
        current = time.monotonic() if now is None else now
        cutoff = current - self.window_seconds
        with self._lock:
            # Entries are in time order, so old ones are all at the left end.
            while self._samples and self._samples[0][0] < cutoff:
                self._samples.popleft()
            samples = list(self._samples)

        count = len(samples)
        errors = sum(1 for _, status, _ in samples if is_error(status))
        durations = [duration for _, _, duration in samples]

        return TallySnapshot(
            # Scale to "per minute" in case the window is not exactly 60 s.
            requests_per_min=round(count * 60 / self.window_seconds, 1),
            error_count=errors,
            error_rate=round(errors / count, 4) if count else 0.0,
            p95_latency_ms=round(percentile(durations, 95), 1),
        )

    def clear(self) -> None:
        with self._lock:
            self._samples.clear()


# The one shared scoreboard for this process. The middleware (step 3) writes
# to it, and /metrics (step 4) reads from it.
tally = RequestTally(
    window_seconds=settings.METRICS_WINDOW_SECONDS,
    max_samples=settings.METRICS_MAX_SAMPLES,
)


# ---------------------------------------------------------------------------
# Part 2 - the request middleware
# ---------------------------------------------------------------------------
#
# For every API request it:
#   1. starts a timer
#   2. lets the normal app code run
#   3. writes ONE JSON log line (method, route pattern, status, duration)
#   4. adds the request to the scoreboard
#
# Example log line for opening the Items page:
#   {"level": "INFO", "logger": "app.request", "msg": "request", "method": "GET",
#    "route": "/api/v1/items/", "status_code": 200, "duration_ms": 31.2}
#
# It only WATCHES: it never changes the response the user gets.

request_logger = logging.getLogger("app.request")

# The fake user sends this header. Its requests are logged (marked
# synthetic) but NOT counted, so its traffic can't hide a real outage.
SYNTHETIC_HEADER = "x-nightshift-synthetic"

# Only requests under this prefix are observed. Website files (JS, CSS,
# images) are not app logic and would only add noise.
API_PREFIX = "/api/"

# Monitoring calls: called every few seconds by Docker / the watcher. Logging
# them would flood the log, and counting them would make the app look busy
# even when no real user is there.
SKIP_PATHS = frozenset(
    {
        f"{settings.API_V1_STR}/utils/health-check/",
        f"{settings.API_V1_STR}/health",
        f"{settings.API_V1_STR}/health/",
        f"{settings.API_V1_STR}/metrics",
        f"{settings.API_V1_STR}/metrics/",
    }
)


def route_pattern(request: Request) -> str:
    """The route TEMPLATE, e.g. "/api/v1/items/{id}", not ".../items/3f2a-...".

    Grouping by template lets the agent say "/items/{id} failed 240 times",
    and keeps ids out of the logs. If no route matched (a 404 for an unknown
    URL) we fall back to the plain path. The query string (?token=...) is
    never included.

    How: take the real path and swap each matched value back for its name.
        path        /api/v1/items/3f2a-1234
        path_params {"id": "3f2a-1234"}
        result      /api/v1/items/{id}
    (We don't use route.path: with routers included under a prefix, newer
    FastAPI versions store only the route's own part, e.g. "/items/{id}"
    without "/api/v1".)
    """
    path = request.url.path
    if request.scope.get("route") is None:
        return path
    params: dict[str, object] = request.scope.get("path_params") or {}
    if not params:
        return path
    name_for_value = {str(value): name for name, value in params.items()}
    return "/".join(
        f"{{{name_for_value[segment]}}}" if segment in name_for_value else segment
        for segment in path.split("/")
    )


def level_for(status_code: int) -> int:
    if status_code >= 500:
        return logging.ERROR  # the app broke
    if status_code >= 400:
        return logging.WARNING  # user mistake; the app worked
    return logging.INFO


def install_request_observer(
    app: FastAPI,
    request_tally: RequestTally | None = None,
) -> None:
    """Attach the middleware to `app`. Tests pass their own tally."""
    board = tally if request_tally is None else request_tally

    @app.middleware("http")
    async def observe_request(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        path = request.url.path
        if not path.startswith(API_PREFIX) or path in SKIP_PATHS:
            return await call_next(request)

        synthetic = request.headers.get(SYNTHETIC_HEADER) == "1"
        start = time.perf_counter()

        try:
            response = await call_next(request)
        except Exception as exc:
            # The app crashed. FastAPI will still turn this into a 500 for
            # the user; we record it and let the crash continue unchanged.
            duration_ms = round((time.perf_counter() - start) * 1000, 1)
            request_logger.error(
                "request failed",
                exc_info=True,  # adds error_type + traceback to the line
                extra={
                    "method": request.method,
                    "route": route_pattern(request),
                    "status_code": 500,
                    "duration_ms": duration_ms,
                    "error_type": type(exc).__name__,
                    "synthetic": synthetic or None,
                },
            )
            if not synthetic:
                board.record(500, duration_ms)
            raise

        duration_ms = round((time.perf_counter() - start) * 1000, 1)
        status = response.status_code
        request_logger.log(
            level_for(status),
            "request",
            extra={
                "method": request.method,
                "route": route_pattern(request),
                "status_code": status,
                "duration_ms": duration_ms,
                # None -> field left out of the line for normal requests
                "synthetic": synthetic or None,
            },
        )
        if not synthetic:
            board.record(status, duration_ms)
        return response
