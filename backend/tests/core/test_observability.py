import threading

from app.core.observability import RequestTally, is_error, percentile


def test_empty_tally_is_all_zero() -> None:
    snap = RequestTally().snapshot(now=100)

    assert snap.requests_per_min == 0
    assert snap.error_count == 0
    assert snap.error_rate == 0.0  # no divide-by-zero
    assert snap.p95_latency_ms == 0.0


def test_error_rate_counts_5xx() -> None:
    tally = RequestTally()
    for _ in range(8):
        tally.record(200, 30, now=10)
    tally.record(500, 15, now=10)
    tally.record(503, 20, now=10)

    snap = tally.snapshot(now=10)

    assert snap.requests_per_min == 10
    assert snap.error_count == 2
    assert snap.error_rate == 0.2


def test_4xx_are_not_errors() -> None:
    tally = RequestTally()
    for status in (200, 400, 401, 403, 404, 422):
        tally.record(status, 10, now=10)

    snap = tally.snapshot(now=10)

    assert snap.error_count == 0
    assert snap.error_rate == 0.0


def test_is_error_boundaries() -> None:
    assert not is_error(499)
    assert is_error(500)
    assert is_error(599)


def test_p95_latency_example_from_plan() -> None:
    # 7 normal requests, a 404, two 500s, the slowest takes 900 ms.
    tally = RequestTally()
    for ms in (20, 25, 30, 30, 35, 40, 40):
        tally.record(200, ms, now=10)
    tally.record(404, 10, now=10)
    tally.record(500, 15, now=10)
    tally.record(500, 900, now=10)

    snap = tally.snapshot(now=10)

    assert snap.requests_per_min == 10
    assert snap.error_rate == 0.2
    assert snap.p95_latency_ms == 900


def test_percentile_nearest_rank() -> None:
    values = [float(v) for v in range(1, 101)]  # 1..100

    assert percentile(values, 95) == 95
    assert percentile(values, 50) == 50
    assert percentile([42.0], 95) == 42
    assert percentile([], 95) == 0.0


def test_old_entries_fall_out_of_the_window() -> None:
    tally = RequestTally(window_seconds=60)
    tally.record(500, 100, now=0)  # old error
    tally.record(200, 20, now=50)
    tally.record(200, 30, now=70)

    snap = tally.snapshot(now=70)  # window is 10..70, so the t=0 entry is gone

    assert snap.requests_per_min == 2
    assert snap.error_rate == 0.0


def test_everything_expires_when_traffic_stops() -> None:
    tally = RequestTally(window_seconds=60)
    tally.record(500, 100, now=0)

    assert tally.snapshot(now=61).requests_per_min == 0


def test_requests_per_min_scales_with_window() -> None:
    tally = RequestTally(window_seconds=30)
    for _ in range(10):
        tally.record(200, 10, now=5)

    # 10 requests in 30 s = 20 per minute
    assert tally.snapshot(now=5).requests_per_min == 20


def test_max_samples_cap_drops_oldest() -> None:
    tally = RequestTally(max_samples=5)
    tally.record(500, 10, now=1)  # oldest: will be pushed out
    for _ in range(5):
        tally.record(200, 10, now=2)

    snap = tally.snapshot(now=2)

    assert snap.requests_per_min == 5
    assert snap.error_count == 0


def test_many_threads_lose_nothing() -> None:
    tally = RequestTally()

    def worker() -> None:
        for _ in range(1000):
            tally.record(200, 1, now=1)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert tally.snapshot(now=1).requests_per_min == 10_000


def test_clear() -> None:
    tally = RequestTally()
    tally.record(500, 10, now=1)
    tally.clear()

    assert tally.snapshot(now=1).requests_per_min == 0
