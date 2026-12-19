"""Cache tests. They use the real Redis container, in database 1 (see
scripts/test-safe.sh), never database 0 which holds the real app's cache."""

import json
import logging
from collections.abc import Generator

import pytest
import redis
from fastapi.testclient import TestClient
from redis.backoff import NoBackoff
from redis.retry import Retry

from app.api.routes import monitoring
from app.core import cache
from app.core.config import settings
from app.main import app
from app.models import ItemsPublic

ITEMS_URL = f"{settings.API_V1_STR}/items/"


@pytest.fixture(autouse=True)
def clean_test_cache() -> None:
    db_index = cache.client.connection_pool.connection_kwargs.get("db", 0)
    # Safety: only ever wipe a TEST database, never the real cache (db 0).
    assert db_index != 0, "tests must run with REDIS_URL pointing at db 1"
    cache.client.flushdb()


@pytest.fixture
def cache_lines() -> Generator[list[tuple[str, str]]]:
    lines: list[tuple[str, str]] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append((record.levelname, record.getMessage()))

    handler = Collect()
    logger = logging.getLogger("app.cache")
    logger.addHandler(handler)
    yield lines
    logger.removeHandler(handler)


@pytest.fixture
def unreachable_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """Swap in a client pointing at a port where nothing listens."""
    dead = redis.Redis(
        host="localhost",
        port=1,
        socket_timeout=0.2,
        socket_connect_timeout=0.2,
        retry=Retry(NoBackoff(), 0),  # same as the real client
        decode_responses=True,
    )
    monkeypatch.setattr(cache, "client", dead)
    monkeypatch.setattr(cache, "_last_warning", 0.0)


def _my_id(client: TestClient, headers: dict[str, str]) -> str:
    return str(
        client.get(f"{settings.API_V1_STR}/users/me", headers=headers).json()["id"]
    )


def _keys() -> list[str]:
    return sorted(str(k) for k in cache.client.keys("app:items:*"))


# --- the helpers on their own ------------------------------------------------


def test_real_client_does_not_retry() -> None:
    # A down cache must fail at once, not after ~4 s of library retries.
    retry = cache.client.get_retry()
    assert retry is not None
    assert retry.get_retries() == 0


def test_miss_then_hit() -> None:
    assert cache.get_items("u1", 0, 100) is None  # miss

    cache.set_items("u1", 0, 100, ItemsPublic(data=[], count=0))

    hit = cache.get_items("u1", 0, 100)
    assert hit is not None
    assert hit.count == 0
    assert cache.client.ttl("app:items:u1:0:100") > 0  # expiry is set


# --- through the API ---------------------------------------------------------


def test_list_is_stored_then_served_from_cache(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    me = _my_id(client, normal_user_token_headers)
    first = client.get(ITEMS_URL, headers=normal_user_token_headers).json()
    key = f"app:items:{me}:0:100"
    assert key in _keys()

    # Change the note directly in Redis. If the next answer shows the change,
    # it came from the cache and not from Postgres.
    tampered = dict(first, count=999)
    cache.client.set(key, json.dumps(tampered))

    second = client.get(ITEMS_URL, headers=normal_user_token_headers).json()
    assert second["count"] == 999


def test_create_update_delete_invalidate(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    h = normal_user_token_headers

    before = client.get(ITEMS_URL, headers=h).json()["count"]

    created = client.post(ITEMS_URL, headers=h, json={"title": "cache test"}).json()
    after_create = client.get(ITEMS_URL, headers=h).json()
    assert after_create["count"] == before + 1

    client.put(f"{ITEMS_URL}{created['id']}", headers=h, json={"title": "renamed"})
    titles = [i["title"] for i in client.get(ITEMS_URL, headers=h).json()["data"]]
    assert "renamed" in titles

    client.delete(f"{ITEMS_URL}{created['id']}", headers=h)
    assert client.get(ITEMS_URL, headers=h).json()["count"] == before


def test_users_have_separate_notes(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    superuser_token_headers: dict[str, str],
) -> None:
    me = _my_id(client, normal_user_token_headers)
    client.get(ITEMS_URL, headers=normal_user_token_headers)
    client.get(ITEMS_URL, headers=superuser_token_headers)

    assert _keys() == sorted([f"app:items:{me}:0:100", "app:items:all:0:100"])


def test_users_change_also_refreshes_admin_list(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    superuser_token_headers: dict[str, str],
) -> None:
    before = client.get(ITEMS_URL, headers=superuser_token_headers).json()["count"]

    created = client.post(
        ITEMS_URL, headers=normal_user_token_headers, json={"title": "for admin"}
    ).json()

    after = client.get(ITEMS_URL, headers=superuser_token_headers).json()["count"]
    assert after == before + 1
    client.delete(f"{ITEMS_URL}{created['id']}", headers=normal_user_token_headers)


@pytest.mark.usefixtures("unreachable_redis")
def test_redis_down_falls_back_to_database(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    cache_lines: list[tuple[str, str]],
) -> None:
    response = client.get(ITEMS_URL, headers=normal_user_token_headers)

    assert response.status_code == 200
    assert "count" in response.json()
    assert cache_lines[0][0] == "WARNING"
    assert "cache unavailable" in cache_lines[0][1]


@pytest.mark.usefixtures("unreachable_redis")
def test_redis_down_warning_is_not_repeated(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    cache_lines: list[tuple[str, str]],
) -> None:
    for _ in range(3):
        client.get(ITEMS_URL, headers=normal_user_token_headers)

    assert len(cache_lines) == 1  # throttled to once per 30 s


def test_broken_cache_data_fails_loudly(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    cache_lines: list[tuple[str, str]],
) -> None:
    me = _my_id(client, normal_user_token_headers)
    key = f"app:items:{me}:0:100"
    cache.client.set(key, "this is not json{{{")

    real_server = TestClient(app, raise_server_exceptions=False)
    response = real_server.get(ITEMS_URL, headers=normal_user_token_headers)

    assert response.status_code == 500
    assert ("ERROR", f"cache value unreadable for key {key}") in cache_lines


# --- /health -----------------------------------------------------------------


def test_health_ok_includes_redis(client: TestClient) -> None:
    monitoring._last_status = None
    body = client.get(f"{settings.API_V1_STR}/health").json()

    assert body["checks"]["redis"]["status"] == "ok"
    assert body["status"] == "ok"


@pytest.mark.usefixtures("unreachable_redis")
def test_health_degraded_when_redis_down(client: TestClient) -> None:
    monitoring._last_status = None
    response = client.get(f"{settings.API_V1_STR}/health")

    assert response.status_code == 200  # degraded is not "down"
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"]["redis"]["status"] == "down"
    assert body["checks"]["db"]["status"] == "ok"
