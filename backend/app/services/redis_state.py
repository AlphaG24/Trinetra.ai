"""
backend/app/services/redis_state.py

Distributed Redis-backed state helper (via Upstash REST API) with seamless
in-memory fallback for local development and unit tests.
Synchronizes caches, room locks, and sliding-window rate limits across
horizontally scaled worker instances.
"""

import os
import json
import time
import logging
import threading
from typing import Any, Dict, Optional, Tuple
from collections import defaultdict

import httpx

logger = logging.getLogger("RedisState")

_LOCAL_KV: Dict[str, Tuple[str, float]] = {}
_LOCAL_ZSET: Dict[str, list] = defaultdict(list)
_LOCAL_LOCK = threading.Lock()


def _upstash_creds() -> Tuple[str, str]:
    url = (os.getenv("UPSTASH_REDIS_REST_URL") or "").strip().rstrip("/")
    token = (os.getenv("UPSTASH_REDIS_REST_TOKEN") or "").strip()
    return url, token


def is_redis_configured() -> bool:
    url, token = _upstash_creds()
    return bool(url and token)


def _upstash_cmd(args: list) -> Any:
    url, token = _upstash_creds()
    if not url or not token:
        return None
    try:
        with httpx.Client(timeout=1.5) as client:
            resp = client.post(
                url,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json=args,
            )
            if resp.status_code == 200:
                return resp.json().get("result")
    except Exception as e:
        logger.debug(f"[RedisState] Upstash command {args[0]} fallback to local: {e}")
    return None


def _upstash_pipeline(commands: list[list]) -> Optional[list]:
    url, token = _upstash_creds()
    if not url or not token:
        return None
    try:
        with httpx.Client(timeout=1.5) as client:
            resp = client.post(
                f"{url}/pipeline",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json=commands,
            )
            if resp.status_code == 200:
                return [item.get("result") for item in resp.json()]
    except Exception as e:
        logger.debug(f"[RedisState] Upstash pipeline fallback to local: {e}")
    return None


def get_json(key: str) -> Optional[Any]:
    if is_redis_configured():
        raw = _upstash_cmd(["GET", key])
        if raw is not None:
            try:
                return json.loads(raw)
            except Exception:
                return raw
    with _LOCAL_LOCK:
        entry = _LOCAL_KV.get(key)
        if not entry:
            return None
        raw_val, exp = entry
        if exp and time.time() > exp:
            _LOCAL_KV.pop(key, None)
            return None
        try:
            return json.loads(raw_val)
        except Exception:
            return raw_val


def set_json(key: str, value: Any, ttl_seconds: int = 300) -> None:
    payload = json.dumps(value)
    if is_redis_configured():
        _upstash_cmd(["SET", key, payload, "EX", str(max(1, int(ttl_seconds)))])
    with _LOCAL_LOCK:
        exp = time.time() + ttl_seconds if ttl_seconds > 0 else 0.0
        _LOCAL_KV[key] = (payload, exp)


def delete_key(key: str) -> None:
    if is_redis_configured():
        _upstash_cmd(["DEL", key])
    with _LOCAL_LOCK:
        _LOCAL_KV.pop(key, None)


def delete_prefix(prefix: str) -> None:
    """Clear all local keys with prefix and best-effort scan-delete in Redis."""
    if is_redis_configured():
        res = _upstash_cmd(["SCAN", "0", "MATCH", f"{prefix}*", "COUNT", "200"])
        if isinstance(res, list) and len(res) >= 2 and isinstance(res[1], list) and res[1]:
            _upstash_cmd(["DEL", *res[1]])
    with _LOCAL_LOCK:
        for k in [k for k in _LOCAL_KV if k.startswith(prefix)]:
            _LOCAL_KV.pop(k, None)


def acquire_room_lock(room_name: str, ttl_seconds: int = 3600) -> bool:
    """Distributed room lock so two horizontally scaled workers never join the same room."""
    if not room_name:
        return False
    lock_key = f"vaakriti:room_lock:{room_name}"
    if is_redis_configured():
        res = _upstash_cmd(["SET", lock_key, str(os.getpid()), "NX", "EX", str(ttl_seconds)])
        if res is not None:
            acquired = res == "OK"
            if acquired:
                with _LOCAL_LOCK:
                    _LOCAL_KV[lock_key] = ("1", time.time() + ttl_seconds)
            return acquired
    with _LOCAL_LOCK:
        entry = _LOCAL_KV.get(lock_key)
        if entry and (entry[1] == 0 or time.time() <= entry[1]):
            return False
        _LOCAL_KV[lock_key] = ("1", time.time() + ttl_seconds)
        return True


def release_room_lock(room_name: str) -> None:
    if not room_name:
        return
    delete_key(f"vaakriti:room_lock:{room_name}")


def sliding_window_allow(
    key: str,
    window_seconds: int,
    max_count: int,
    now: Optional[float] = None,
) -> Tuple[bool, int, int]:
    """
    Distributed sliding-window rate limiter.
    Returns (allowed, remaining, retry_after_seconds).
    """
    current_time = now if now is not None else time.time()
    cutoff = current_time - window_seconds

    if is_redis_configured():
        member = f"{current_time:.6f}"
        results = _upstash_pipeline([
            ["ZREMRANGEBYSCORE", key, "-inf", str(cutoff)],
            ["ZRANGE", key, "0", "-1"],
        ])
        if isinstance(results, list) and len(results) == 2:
            existing = results[1] or []
            if len(existing) >= max_count:
                try:
                    oldest = float(existing[0].split(":")[0])
                except Exception:
                    oldest = current_time
                retry_after = max(1, int(oldest + window_seconds - current_time))
                return False, 0, retry_after
            _upstash_pipeline([
                ["ZADD", key, str(current_time), member],
                ["EXPIRE", key, str(window_seconds + 5)],
            ])
            remaining = max(0, max_count - (len(existing) + 1))
            return True, remaining, 0

    with _LOCAL_LOCK:
        _LOCAL_ZSET[key] = [t for t in _LOCAL_ZSET[key] if t > cutoff]
        count = len(_LOCAL_ZSET[key])
        if count >= max_count:
            oldest = _LOCAL_ZSET[key][0]
            retry_after = max(1, int(oldest + window_seconds - current_time))
            return False, 0, retry_after
        _LOCAL_ZSET[key].append(current_time)
        remaining = max(0, max_count - len(_LOCAL_ZSET[key]))
        return True, remaining, 0
