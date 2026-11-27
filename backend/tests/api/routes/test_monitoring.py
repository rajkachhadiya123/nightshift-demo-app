from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.routes.monitoring import read_memory_mb
from app.core.config import settings
from app.core.observability import tally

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
