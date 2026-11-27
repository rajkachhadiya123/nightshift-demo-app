"""Tests for the request middleware, using a tiny practice app (no database)."""

import json
import logging
from collections.abc import Generator

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core.log_config import JsonFormatter
from app.core.observability import (
    SYNTHETIC_HEADER,
    RequestTally,
    install_request_observer,
)


class ListHandler(logging.Handler):
    """Collects formatted JSON lines in a list instead of writing a file."""

    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(JsonFormatter())
        self.lines: list[dict[str, object]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(json.loads(self.format(record)))


@pytest.fixture
def captured() -> Generator[ListHandler]:
    handler = ListHandler()
    logger = logging.getLogger("app.request")
    logger.addHandler(handler)
    yield handler
    logger.removeHandler(handler)


@pytest.fixture
def board() -> RequestTally:
    return RequestTally()


@pytest.fixture
def client(board: RequestTally) -> TestClient:
    app = FastAPI()

    @app.get("/api/v1/ok")
    def ok() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/v1/items/{id}")
    def read_item(id: str) -> dict[str, str]:
        return {"id": id}

    @app.get("/api/v1/forbidden")
    def forbidden() -> None:
        raise HTTPException(status_code=403, detail="nope")

    @app.get("/api/v1/boom")
    def boom() -> None:
        raise RuntimeError("database is down")

    @app.get("/api/v1/utils/health-check/")
    def health_check() -> bool:
        return True

    @app.get("/assets/app.js")
    def asset() -> str:
        return "console.log(1)"

    install_request_observer(app, board)
    # raise_server_exceptions=False: behave like a real server and return a
    # 500 response for a crash, instead of re-raising it inside the test.
    return TestClient(app, raise_server_exceptions=False)


def test_normal_request_logged_and_counted(
    client: TestClient, captured: ListHandler, board: RequestTally
) -> None:
    response = client.get("/api/v1/ok")

    assert response.status_code == 200
    assert len(captured.lines) == 1
    line = captured.lines[0]
    assert line["level"] == "INFO"
    assert line["logger"] == "app.request"
    assert line["method"] == "GET"
    assert line["route"] == "/api/v1/ok"
    assert line["status_code"] == 200
    assert isinstance(line["duration_ms"], float)
    assert "synthetic" not in line

    snap = board.snapshot()
    assert snap.requests_per_min == 1
    assert snap.error_count == 0


def test_unknown_url_is_warning_and_not_an_error(
    client: TestClient, captured: ListHandler, board: RequestTally
) -> None:
    response = client.get("/api/v1/does-not-exist")

    assert response.status_code == 404
    line = captured.lines[0]
    assert line["level"] == "WARNING"
    assert line["route"] == "/api/v1/does-not-exist"  # no route matched
    assert board.snapshot().error_count == 0


def test_http_exception_4xx_is_warning(
    client: TestClient, captured: ListHandler, board: RequestTally
) -> None:
    client.get("/api/v1/forbidden")

    assert captured.lines[0]["level"] == "WARNING"
    assert captured.lines[0]["status_code"] == 403
    assert board.snapshot().error_count == 0


def test_crash_is_logged_as_error_and_counted(
    client: TestClient, captured: ListHandler, board: RequestTally
) -> None:
    response = client.get("/api/v1/boom")

    assert response.status_code == 500  # the user still gets a normal 500
    line = captured.lines[0]
    assert line["level"] == "ERROR"
    assert line["status_code"] == 500
    assert line["route"] == "/api/v1/boom"
    assert line["error_type"] == "RuntimeError"
    assert "database is down" in str(line["traceback"])

    snap = board.snapshot()
    assert snap.error_count == 1
    assert snap.error_rate == 1.0


def test_route_pattern_not_real_url(client: TestClient, captured: ListHandler) -> None:
    client.get("/api/v1/items/3f2a-1234")

    assert captured.lines[0]["route"] == "/api/v1/items/{id}"


def test_route_pattern_keeps_router_prefix(
    board: RequestTally, captured: ListHandler
) -> None:
    # Same shape as the real app: routes live in a router that is included
    # under the /api/v1 prefix. The logged route must keep that prefix.
    from fastapi import APIRouter

    router = APIRouter(prefix="/items")

    @router.get("/")
    def list_items() -> list[str]:
        return []

    @router.get("/{id}")
    def get_item(id: str) -> dict[str, str]:
        return {"id": id}

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    install_request_observer(app, board)
    client = TestClient(app)

    client.get("/api/v1/items/")
    client.get("/api/v1/items/abc-123")

    assert captured.lines[0]["route"] == "/api/v1/items/"
    assert captured.lines[1]["route"] == "/api/v1/items/{id}"


def test_health_check_is_skipped(
    client: TestClient, captured: ListHandler, board: RequestTally
) -> None:
    response = client.get("/api/v1/utils/health-check/")

    assert response.status_code == 200
    assert captured.lines == []
    assert board.snapshot().requests_per_min == 0


def test_non_api_paths_are_skipped(
    client: TestClient, captured: ListHandler, board: RequestTally
) -> None:
    response = client.get("/assets/app.js")

    assert response.status_code == 200
    assert captured.lines == []
    assert board.snapshot().requests_per_min == 0


def test_synthetic_request_logged_but_not_counted(
    client: TestClient, captured: ListHandler, board: RequestTally
) -> None:
    client.get("/api/v1/ok", headers={SYNTHETIC_HEADER: "1"})

    assert captured.lines[0]["synthetic"] is True
    assert board.snapshot().requests_per_min == 0


def test_synthetic_crash_logged_but_not_counted(
    client: TestClient, captured: ListHandler, board: RequestTally
) -> None:
    client.get("/api/v1/boom", headers={SYNTHETIC_HEADER: "1"})

    assert captured.lines[0]["level"] == "ERROR"
    assert captured.lines[0]["synthetic"] is True
    assert board.snapshot().requests_per_min == 0


def test_query_string_never_logged(client: TestClient, captured: ListHandler) -> None:
    client.get("/api/v1/ok?token=super-secret-value")

    assert "super-secret-value" not in json.dumps(captured.lines)
