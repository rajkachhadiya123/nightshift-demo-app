"""Redis cache for the items list.

Keys:  app:items:<owner>:<skip>:<limit>
       owner = the user's id, or "all" for the admin's list of everyone's items
Value: the ItemsPublic response as JSON. Expires after CACHE_TTL_SECONDS.

Example:
    1st GET /items/  -> miss -> read Postgres -> store app:items:7f3a..:0:100
    2nd GET /items/  -> hit  -> answer straight from Redis
    create/update/delete an item -> delete that owner's notes (and "all")

Two kinds of failure are handled on purpose in DIFFERENT ways:
  - Redis unreachable or slow (RedisError): log a WARNING and carry on without
    the cache. A cache is optional; users should not notice.
  - Redis returns data we can't read (broken JSON): log an ERROR naming the
    key and let the request fail with 500. That is a real bug, and it is what
    the poisoned_cache_key fault must make visible (fix: delete that key).

Known gap: deleting a USER also deletes their items (database cascade) without
going through these helpers. Those notes simply expire within the TTL.
"""

import logging
import threading
import time
import uuid

import redis
from pydantic import ValidationError
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from app.core.config import settings
from app.models import ItemsPublic

logger = logging.getLogger("app.cache")

KEY_PREFIX = "app:items"
ALL_OWNERS = "all"

# One shared client. It keeps a small pool of connections and is thread-safe.
# decode_responses=True: values come back as str, not bytes.
# retry=Retry(NoBackoff(), 0): NO automatic retries. The library's default is
# 10 retries with growing pauses (~4 s per failed call). For a cache that is
# wrong: if Redis is down we want to fail at once and use the database.
client = redis.Redis.from_url(
    settings.REDIS_URL,
    socket_timeout=settings.CACHE_TIMEOUT_SECONDS,
    socket_connect_timeout=settings.CACHE_TIMEOUT_SECONDS,
    retry=Retry(NoBackoff(), 0),
    decode_responses=True,
)

# While Redis is down every request would warn; log at most once per 30 s.
_WARN_EVERY_SECONDS = 30.0
_last_warning = 0.0
_warn_lock = threading.Lock()


def _warn_unavailable(action: str, exc: RedisError) -> None:
    global _last_warning
    now = time.monotonic()
    with _warn_lock:
        if now - _last_warning < _WARN_EVERY_SECONDS:
            return
        _last_warning = now
    logger.warning(
        f"cache unavailable during {action}, using the database instead",
        extra={"error_type": type(exc).__name__},
    )


def items_key(owner: str, skip: int, limit: int) -> str:
    return f"{KEY_PREFIX}:{owner}:{skip}:{limit}"


def get_items(owner: str, skip: int, limit: int) -> ItemsPublic | None:
    """The cached list, or None on a miss or when Redis is unavailable."""
    key = items_key(owner, skip, limit)
    try:
        raw = client.get(key)
    except RedisError as exc:
        _warn_unavailable("read", exc)
        return None
    if raw is None:
        return None
    try:
        return ItemsPublic.model_validate_json(str(raw))
    except ValidationError:
        # Broken data in the cache: say WHICH key, then fail loudly.
        logger.error(
            f"cache value unreadable for key {key}",
            extra={"error_type": "ValidationError"},
        )
        raise


def set_items(owner: str, skip: int, limit: int, value: ItemsPublic) -> None:
    key = items_key(owner, skip, limit)
    try:
        client.set(key, value.model_dump_json(), ex=settings.CACHE_TTL_SECONDS)
    except RedisError as exc:
        _warn_unavailable("write", exc)


def invalidate_items(owner_id: uuid.UUID) -> None:
    """Delete every cached list that could contain this owner's items:
    their own lists, and the admin's "all" lists."""
    patterns = (f"{KEY_PREFIX}:{owner_id}:*", f"{KEY_PREFIX}:{ALL_OWNERS}:*")
    try:
        for pattern in patterns:
            # SCAN walks the keys in small batches (unlike KEYS, it never
            # blocks Redis), returning the ones matching the pattern.
            keys = list(client.scan_iter(match=pattern, count=100))
            if keys:
                client.delete(*keys)
    except RedisError as exc:
        # Can't delete now; the notes still expire within the TTL.
        _warn_unavailable("invalidate", exc)


def ping() -> None:
    """Raise if Redis does not answer (used by /health)."""
    client.ping()
