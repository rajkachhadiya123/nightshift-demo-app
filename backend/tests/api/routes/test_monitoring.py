import logging
import threading
import time
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.routes import monitoring
from app.api.routes.monitoring import read_memory_mb
from app.core.config import settings
from app.core.observability import tally
from app.models import CheckResult

METRICS_URL = f"{settings.API_V1_STR}/metrics"


@pytest.fixture(autouse=True)
def empty_scoreboard() -> None:
    # The scoreboard is shared by the whole app (and by other tests'
    # requests), so start each test from zero.
    tally.clear()


def test_metrics_shape(client: TestClient) -> None:
    response = client.get(METRICS_URL)

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "generated_at",
        "window_seconds",
        "requests_per_min",
        "error_count",
        "error_rate",
        "p95_latency_ms",
        "db_connections",
        "db_pool_max",
        "memory_mb",
        "uptime_seconds",
    }
    assert body["window_seconds"] == settings.METRICS_WINDOW_SECONDS
    assert body["db_pool_max"] == settings.DB_POOL_SIZE + settings.DB_MAX_OVERFLOW
    assert 0 <= body["db_connections"] <= body["db_pool_max"]
    assert body["uptime_seconds"] >= 0


def test_metrics_needs_no_login(client: TestClient) -> None:
    # No Authorization header at all.
    assert client.get(METRICS_URL).status_code == 200


def test_metrics_follow_the_scoreboard(client: TestClient) -> None:
    for _ in range(8):
        tally.record(200, 30)
    tally.record(500, 15)
    tally.record(500, 900)

    body = client.get(METRICS_URL).json()

    assert body["requests_per_min"] == 10
    assert body["error_count"] == 2
    assert body["error_rate"] == 0.2
    assert body["p95_latency_ms"] == 900


def test_metrics_does_not_count_itself(client: TestClient) -> None:
    for _ in range(5):
        client.get(METRICS_URL)

    assert client.get(METRICS_URL).json()["requests_per_min"] == 0


def test_real_requests_show_up_in_metrics(client: TestClient) -> None:
    client.get(f"{settings.API_V1_STR}/items/")  # no token -> 401, not an error
    client.get(f"{settings.API_V1_STR}/does-not-exist")  # 404, not an error

    body = client.get(METRICS_URL).json()

    assert body["requests_per_min"] == 2
    assert body["error_count"] == 0


def test_generated_at_is_fresh(client: TestClient) -> None:
    body = client.get(METRICS_URL).json()

    generated = datetime.fromisoformat(body["generated_at"])
    if generated.tzinfo is None:
        generated = generated.replace(tzinfo=UTC)
    assert abs((datetime.now(UTC) - generated).total_seconds()) < 5


def test_memory_is_reported_inside_the_container(client: TestClient) -> None:
    memory = client.get(METRICS_URL).json()["memory_mb"]

    assert memory is not None
    assert memory > 0


def test_read_memory_mb_parses_linux_status(tmp_path: Path) -> None:
    status = tmp_path / "status"
    status.write_text("Name:\tpython\nVmRSS:\t   77496 kB\nThreads:\t4\n")

    assert read_memory_mb(status) == 75.7


def test_read_memory_mb_missing_file_returns_none(tmp_path: Path) -> None:
    assert read_memory_mb(tmp_path / "nope") is None


# --- GET /health -------------------------------------------------------------

HEALTH_URL = f"{settings.API_V1_STR}/health"


def _fail(message: str) -> Callable[[], None]:
    def run() -> None:
        raise ConnectionError(message)

    return run


def _ok() -> None:
    return None


@pytest.fixture(autouse=True)
def reset_health_state() -> None:
    monitoring._last_status = None


@pytest.fixture
def health_lines() -> Generator[list[str]]:
    lines: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    handler = Collect()
    logger = logging.getLogger("app.health")
    logger.addHandler(handler)
    yield lines
    logger.removeHandler(handler)


def test_health_ok_with_real_database(client: TestClient) -> None:
    response = client.get(HEALTH_URL)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["checks"]["db"]["status"] == "ok"
    assert body["checks"]["db"]["latency_ms"] >= 0
    assert body["checks"]["db"]["error"] is None


def test_health_needs_no_login(client: TestClient) -> None:
    assert client.get(HEALTH_URL).status_code == 200


def test_health_down_when_critical_part_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        monitoring,
        "HEALTH_CHECKS",
        [monitoring.HealthCheck("db", critical=True, run=_fail("connection refused"))],
    )

    response = client.get(HEALTH_URL)

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "down"
    assert body["checks"]["db"]["status"] == "down"
    assert body["checks"]["db"]["error"] == "ConnectionError: connection refused"


def test_overall_status_rules() -> None:
    db = monitoring.HealthCheck("db", critical=True, run=_ok)
    cache = monitoring.HealthCheck("cache", critical=False, run=_ok)
    up = CheckResult(status="ok", latency_ms=1)
    dead = CheckResult(status="down", latency_ms=1, error="x")

    assert monitoring.overall_status([db, cache], {"db": up, "cache": up}) == "ok"
    assert (
        monitoring.overall_status([db, cache], {"db": up, "cache": dead}) == "degraded"
    )
    assert monitoring.overall_status([db, cache], {"db": dead, "cache": up}) == "down"
    assert monitoring.overall_status([db, cache], {"db": dead, "cache": dead}) == "down"


def test_degraded_still_returns_200(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        monitoring,
        "HEALTH_CHECKS",
        [
            monitoring.HealthCheck("db", critical=True, run=_ok),
            monitoring.HealthCheck("cache", critical=False, run=_fail("no cache")),
        ],
    )

    response = client.get(HEALTH_URL)

    assert response.status_code == 200
    assert response.json()["status"] == "degraded"


def test_hanging_check_is_cut_off(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    def hang() -> None:
        release.wait(5)  # pretend the DB never answers

    monkeypatch.setattr(monitoring, "CHECK_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(
        monitoring, "HEALTH_CHECKS", [monitoring.HealthCheck("db", True, hang)]
    )

    start = time.perf_counter()
    body = client.get(HEALTH_URL).json()
    elapsed = time.perf_counter() - start
    release.set()  # let the background thread finish

    assert elapsed < 1.5
    assert body["status"] == "down"
    assert body["checks"]["db"]["error"] == "timeout after 0.2s"


def test_short_error_is_capped_and_single_line() -> None:
    long = ConnectionError("first line " + "x" * 500 + "\nsecond line")

    message = monitoring.short_error(long)

    assert len(message) == 200
    assert "\n" not in message
    assert message.startswith("ConnectionError: first line")


def test_logs_only_when_status_changes(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, health_lines: list[str]
) -> None:
    ok_checks = [monitoring.HealthCheck("db", True, _ok)]
    down_checks = [monitoring.HealthCheck("db", True, _fail("refused"))]

    for checks in (ok_checks, ok_checks, down_checks, down_checks, ok_checks):
        monkeypatch.setattr(monitoring, "HEALTH_CHECKS", checks)
        client.get(HEALTH_URL)

    assert health_lines == [
        "health changed: ok -> down (db: ConnectionError: refused)",
        "health changed: down -> ok",
    ]


def test_health_is_not_counted_in_metrics(client: TestClient) -> None:
    for _ in range(3):
        client.get(HEALTH_URL)

    assert client.get(METRICS_URL).json()["requests_per_min"] == 0
