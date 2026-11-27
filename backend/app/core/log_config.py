"""JSON logging for the app.

Every log record becomes ONE line of JSON, for example:

    {"ts": "2026-11-27T10:15:02.123Z", "level": "ERROR", "logger": "app.request",
     "msg": "request failed", "route": "/api/v1/items/", "status_code": 500,
     "error_type": "ProgrammingError"}

Why JSON instead of plain text: a program (the NightShift agent) can read and
filter JSON lines reliably, e.g. "all ERROR lines for /items since 16:00".

Lines go to two places:
  - a file (default logs/app.log), rotated when it gets big
  - stdout, so `docker logs` / Docker Desktop still show them
"""

import json
import logging
import sys
import traceback
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

# Extra fields we allow in a log line, passed like:
#   logger.info("request done", extra={"route": "/items", "status_code": 200})
# Only these names are copied, so every line has a predictable shape.
EXTRA_FIELDS: tuple[str, ...] = (
    "route",
    "method",
    "status_code",
    "duration_ms",
    "error_type",
    "version",
    "synthetic",  # true when the request came from the fake user
)

# The parent logger for all our code. "app.utils", "app.request", ... are its
# children, so their records flow up to the handlers attached here.
APP_LOGGER_NAME = "app"


class JsonFormatter(logging.Formatter):
    """Turns one LogRecord into one JSON line."""

    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, Any] = {
            # Timezone-aware UTC time, millisecond precision, "Z" suffix.
            "ts": datetime.fromtimestamp(record.created, tz=UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }

        for field in EXTRA_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                line[field] = value

        # If the log call carried an exception (logger.exception(...)), record
        # its class name and the traceback, so the agent can see what failed.
        if record.exc_info and record.exc_info[0] is not None:
            exc_type, exc_value, exc_tb = record.exc_info
            line.setdefault("error_type", exc_type.__name__)
            line["traceback"] = "".join(
                traceback.format_exception(exc_type, exc_value, exc_tb)
            )

        # default=str: never crash on a value json can't handle (e.g. UUID).
        return json.dumps(line, default=str)


def setup_logging(
    log_file: str | Path,
    *,
    level: int = logging.INFO,
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 3,
) -> logging.Logger:
    """Attach JSON handlers (file + stdout) to the "app" logger.

    Rotation: when the file reaches max_bytes it is renamed to app.log.1
    (older ones shift to .2, .3) and a fresh app.log starts. Only
    backup_count old files are kept, so the disk never fills up.

    Safe to call more than once (e.g. on dev auto-reload): existing
    handlers are replaced, never duplicated.
    """
    log_path = Path(log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(APP_LOGGER_NAME)
    logger.setLevel(level)

    for old in list(logger.handlers):
        logger.removeHandler(old)
        old.close()

    formatter = JsonFormatter()

    file_handler = RotatingFileHandler(
        log_path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setFormatter(formatter)
    logger.addHandler(stdout_handler)

    # Don't also pass records to the root logger, which would print them a
    # second time as plain text (app/utils.py calls logging.basicConfig).
    logger.propagate = False

    return logger
