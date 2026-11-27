"""In-memory request tally: the "scoreboard" behind /metrics.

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
"""

import math
import threading
import time
from collections import deque
from dataclasses import dataclass

from app.core.config import settings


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
