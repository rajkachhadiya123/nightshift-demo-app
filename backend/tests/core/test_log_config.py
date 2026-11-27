import json
import logging
from collections.abc import Generator
from pathlib import Path

import pytest

from app.core.log_config import APP_LOGGER_NAME, JsonFormatter, setup_logging


def _record(
    msg: str = "hello", level: int = logging.INFO, **extra: object
) -> logging.LogRecord:
    record = logging.LogRecord(
        name="app.test",
        level=level,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=(),
        exc_info=None,
    )
    for key, value in extra.items():
        setattr(record, key, value)
    return record


@pytest.fixture
def restore_app_logger() -> Generator[None]:
    """setup_logging() changes the global "app" logger; put it back afterwards."""
    logger = logging.getLogger(APP_LOGGER_NAME)
    saved = (list(logger.handlers), logger.level, logger.propagate)
    yield
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    handlers, level, propagate = saved
    for handler in handlers:
        logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = propagate


# --- JsonFormatter ---------------------------------------------------------


def test_formatter_outputs_one_json_line_with_base_fields() -> None:
    line = JsonFormatter().format(_record("item created", logging.WARNING))

    assert "\n" not in line
    data = json.loads(line)
    assert data["msg"] == "item created"
    assert data["level"] == "WARNING"
    assert data["logger"] == "app.test"
    assert data["ts"].endswith("Z")


def test_formatter_includes_known_extras_only() -> None:
    record = _record(route="/api/v1/items/", status_code=500, password="secret")

    data = json.loads(JsonFormatter().format(record))

    assert data["route"] == "/api/v1/items/"
    assert data["status_code"] == 500
    assert "password" not in data  # unknown extras are never written


def test_formatter_records_exception_type_and_traceback() -> None:
    try:
        raise ValueError("bad value")
    except ValueError:
        import sys

        record = _record("failed", logging.ERROR)
        record.exc_info = sys.exc_info()

    data = json.loads(JsonFormatter().format(record))

    assert data["error_type"] == "ValueError"
    assert "bad value" in data["traceback"]


def test_formatter_handles_non_json_values() -> None:
    import uuid

    value = uuid.uuid4()
    data = json.loads(JsonFormatter().format(_record(route=value)))

    assert data["route"] == str(value)


# --- setup_logging ----------------------------------------------------------


@pytest.mark.usefixtures("restore_app_logger")
def test_setup_logging_writes_json_lines_to_file(tmp_path: Path) -> None:
    log_file = tmp_path / "nested" / "app.log"
    setup_logging(log_file)

    logging.getLogger("app.request").info("request done", extra={"status_code": 200})
    for handler in logging.getLogger(APP_LOGGER_NAME).handlers:
        handler.flush()

    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["msg"] == "request done"
    assert data["logger"] == "app.request"
    assert data["status_code"] == 200


@pytest.mark.usefixtures("restore_app_logger")
def test_setup_logging_twice_does_not_duplicate_lines(tmp_path: Path) -> None:
    log_file = tmp_path / "app.log"
    setup_logging(log_file)
    setup_logging(log_file)

    logging.getLogger("app.x").info("once")
    for handler in logging.getLogger(APP_LOGGER_NAME).handlers:
        handler.flush()

    assert len(log_file.read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.usefixtures("restore_app_logger")
def test_setup_logging_rotates_big_files(tmp_path: Path) -> None:
    log_file = tmp_path / "app.log"
    setup_logging(log_file, max_bytes=500, backup_count=2)

    logger = logging.getLogger("app.x")
    for i in range(50):
        logger.info("line %d %s", i, "x" * 50)

    assert (tmp_path / "app.log.1").exists()
    assert (tmp_path / "app.log.2").exists()
    assert not (tmp_path / "app.log.3").exists()  # only backup_count kept
