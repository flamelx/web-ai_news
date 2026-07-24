"""Redis-backed ephemeral cache, locks, and rate limits with local fallback."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import threading
import time
from typing import Any, Optional

import redis

logger = logging.getLogger("ai-news-hub.cache")

REDIS_URL = os.getenv("REDIS_URL", "").strip()
KEY_PREFIX = os.getenv("REDIS_KEY_PREFIX", "ai-news:v1").strip(":")
_local: dict[str, tuple[float, Any]] = {}
_local_lock = threading.Lock()
_last_redis_warning = 0.0
_metrics = {"hits": 0, "misses": 0, "errors": 0, "rate_rejected": 0, "locks_contended": 0}

client: Optional[redis.Redis] = None
if REDIS_URL:
    client = redis.Redis.from_url(
        REDIS_URL,
        decode_responses=False,
        socket_connect_timeout=0.15,
        socket_timeout=0.25,
        health_check_interval=30,
        retry_on_timeout=False,
    )


def _key(key: str) -> str:
    return f"{KEY_PREFIX}:{key}"


def _warn(exc: Exception) -> None:
    global _last_redis_warning
    _metrics["errors"] += 1
    now = time.time()
    if now - _last_redis_warning >= 60:
        logger.warning("Redis unavailable; using local fallback: %s", exc)
        _last_redis_warning = now


def _local_get(key: str) -> Any:
    with _local_lock:
        item = _local.get(key)
        if item and item[0] > time.time():
            return item[1]
        _local.pop(key, None)
    return None


def _local_set(key: str, value: Any, ttl: int) -> None:
    with _local_lock:
        _local[key] = (time.time() + ttl, value)


def get_json(key: str) -> Any:
    """Return a JSON cache entry. Redis misses do not resurrect stale local values."""
    if client is not None:
        try:
            payload = client.get(_key(f"cache:{key}"))
            if payload is None:
                _metrics["misses"] += 1
                return None
            _metrics["hits"] += 1
            return json.loads(payload)
        except (redis.RedisError, ValueError, TypeError) as exc:
            _warn(exc)
    return _local_get(key)


def set_json(key: str, value: Any, ttl: int) -> None:
    if client is not None:
        try:
            payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            client.set(_key(f"cache:{key}"), payload, ex=max(1, ttl))
            return
        except (redis.RedisError, TypeError, ValueError) as exc:
            _warn(exc)
    _local_set(key, value, ttl)


def clear(prefix: str = "") -> int:
    """Invalidate shared cache keys and any process-local fallback entries."""
    deleted = 0
    with _local_lock:
        keys = [key for key in _local if key.startswith(prefix)] if prefix else list(_local)
        for key in keys:
            _local.pop(key, None)
        deleted += len(keys)
    if client is not None:
        try:
            pattern = _key(f"cache:{prefix}*")
            batch: list[bytes] = []
            for key in client.scan_iter(match=pattern, count=200):
                batch.append(key)
                if len(batch) >= 200:
                    deleted += client.unlink(*batch)
                    batch.clear()
            if batch:
                deleted += client.unlink(*batch)
        except redis.RedisError as exc:
            _warn(exc)
    return deleted


_RATE_SCRIPT = """
local current = redis.call('INCRBY', KEYS[1], ARGV[1])
if current == tonumber(ARGV[1]) then
  redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return current
"""


def rate_limit(scope: str, identity: str, amount: int, limit: int, window: int) -> bool:
    """Return True when allowed. Redis provides a cross-pod fixed-window counter."""
    digest = hashlib.sha256(identity.encode()).hexdigest()[:32]
    key = f"rate:{scope}:{digest}"
    if client is not None:
        try:
            current = int(client.eval(_RATE_SCRIPT, 1, _key(key), amount, window))
            allowed = current <= limit
            if not allowed:
                _metrics["rate_rejected"] += 1
            return allowed
        except redis.RedisError as exc:
            _warn(exc)
    local_key = f"rate-local:{key}"
    current = _local_get(local_key) or 0
    current += amount
    _local_set(local_key, current, window)
    return current <= limit


_UNLOCK_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


def acquire_lock(name: str, ttl: int = 30) -> Optional[str]:
    """Acquire a short Redis lease. None means another process owns it or Redis is absent."""
    if client is None:
        return None
    token = secrets.token_hex(16)
    try:
        acquired = token if client.set(_key(f"lock:{name}"), token, nx=True, ex=ttl) else None
        if not acquired:
            _metrics["locks_contended"] += 1
        return acquired
    except redis.RedisError as exc:
        _warn(exc)
        return None


def release_lock(name: str, token: Optional[str]) -> None:
    if client is None or not token:
        return
    try:
        client.eval(_UNLOCK_SCRIPT, 1, _key(f"lock:{name}"), token)
    except redis.RedisError as exc:
        _warn(exc)


def available() -> bool:
    if client is None:
        return False
    try:
        return bool(client.ping())
    except redis.RedisError:
        return False


def metrics_snapshot() -> dict[str, int]:
    return dict(_metrics)
