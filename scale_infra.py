"""Production scaling helpers: Redis/in-memory TTL cache, rate limiting, and bounded async workers."""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import json
import os
import threading
import time

try:
    import redis
    REDIS_LIB_OK = True
except ImportError:
    REDIS_LIB_OK = False

_CACHE_LOCK = threading.Lock()
_MEM_CACHE = OrderedDict()  # key -> (expires_at, serialized_json)
_MEM_CACHE_MAX = int(os.getenv("MEM_CACHE_MAX", "5000"))

_RATE_LOCK = threading.Lock()
_MEM_RATE = OrderedDict()  # key -> (window_reset_ts, count)

_REDIS_LOCK = threading.Lock()
_REDIS_CLIENT = None
_REDIS_INIT_DONE = False

_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(2, int(os.getenv("BG_WORKERS", "8"))),
    thread_name_prefix="skillstack-bg",
)


def get_redis_client():
    """Lazily initialize and return shared Redis client if REDIS_URL is configured."""
    global _REDIS_CLIENT, _REDIS_INIT_DONE
    if _REDIS_INIT_DONE:
        return _REDIS_CLIENT
    with _REDIS_LOCK:
        if _REDIS_INIT_DONE:
            return _REDIS_CLIENT
        _REDIS_INIT_DONE = True
        url = os.getenv("REDIS_URL", "").strip()
        if url and REDIS_LIB_OK:
            try:
                client = redis.from_url(
                    url,
                    decode_responses=True,
                    socket_timeout=1.5,
                    socket_connect_timeout=1.5,
                    retry_on_timeout=True,
                )
                client.ping()
                _REDIS_CLIENT = client
            except Exception as err:
                print(f"Redis fallback to in-memory cache: {err}")
                _REDIS_CLIENT = None
    return _REDIS_CLIENT


def _mem_cache_prune():
    now = time.time()
    expired = [k for k, (exp, _) in _MEM_CACHE.items() if exp <= now]
    for k in expired:
        _MEM_CACHE.pop(k, None)
    while len(_MEM_CACHE) > _MEM_CACHE_MAX:
        _MEM_CACHE.popitem(last=False)


def cache_get(key, default=None):
    """Retrieve JSON-serialized value from Redis or bounded thread-safe memory cache."""
    r = get_redis_client()
    if r is not None:
        try:
            raw = r.get(f"ss:{key}")
            if raw is not None:
                return json.loads(raw)
        except Exception:
            pass

    now = time.time()
    with _CACHE_LOCK:
        item = _MEM_CACHE.get(key)
        if not item:
            return default
        exp, raw = item
        if exp <= now:
            _MEM_CACHE.pop(key, None)
            return default
        _MEM_CACHE.move_to_end(key)
        try:
            return json.loads(raw)
        except Exception:
            return default


def cache_set(key, value, ttl_seconds=60):
    """Store JSON-serializable value with TTL in Redis (if configured) and memory cache."""
    ttl = max(1, int(ttl_seconds))
    raw = json.dumps(value, default=str)
    r = get_redis_client()
    if r is not None:
        try:
            r.setex(f"ss:{key}", ttl, raw)
        except Exception:
            pass

    with _CACHE_LOCK:
        _MEM_CACHE[key] = (time.time() + ttl, raw)
        _MEM_CACHE.move_to_end(key)
        if len(_MEM_CACHE) > _MEM_CACHE_MAX:
            _mem_cache_prune()


def cache_delete(key):
    """Invalidate a cached key in both Redis and local memory."""
    r = get_redis_client()
    if r is not None:
        try:
            r.delete(f"ss:{key}")
        except Exception:
            pass
    with _CACHE_LOCK:
        _MEM_CACHE.pop(key, None)


def get_client_ip(req):
    """Resolve real client IP safely behind Cloudflare / Load Balancer / Render proxies."""
    cf_ip = (req.headers.get("CF-Connecting-IP") or "").strip()
    if cf_ip:
        return cf_ip
    xff = (req.headers.get("X-Forwarded-For") or "").strip()
    if xff:
        return xff.split(",")[0].strip()
    return (req.remote_addr or "unknown").strip()


def check_rate_limit(bucket_key, max_calls=30, window_seconds=60):
    """Return True if request is within limit, False if rate-limited."""
    r = get_redis_client()
    if r is not None:
        try:
            rk = f"ss:rl:{bucket_key}"
            count = r.incr(rk)
            if count == 1:
                r.expire(rk, max(1, int(window_seconds)))
            return int(count) <= int(max_calls)
        except Exception:
            pass

    now = time.time()
    with _RATE_LOCK:
        entry = _MEM_RATE.get(bucket_key)
        if not entry or entry[0] <= now:
            _MEM_RATE[bucket_key] = (now + window_seconds, 1)
            _MEM_RATE.move_to_end(bucket_key)
            while len(_MEM_RATE) > 10000:
                _MEM_RATE.popitem(last=False)
            return True
        reset_at, count = entry
        count += 1
        _MEM_RATE[bucket_key] = (reset_at, count)
        _MEM_RATE.move_to_end(bucket_key)
        return count <= max_calls


def submit_bg_task(fn, *args, **kwargs):
    """Submit non-blocking work onto bounded worker pool."""
    try:
        return _EXECUTOR.submit(fn, *args, **kwargs)
    except Exception as err:
        print(f"Background task queue note: {err}")
        return None


def sync_redis_leaderboard_user(user_id, score_val):
    """Update user's global score in Redis Sorted Set when Redis is enabled."""
    r = get_redis_client()
    if r is None or not user_id:
        return
    try:
        r.zadd("ss:lb:scores", {str(int(user_id)): float(score_val or 0)})
    except Exception:
        pass


def get_redis_leaderboard_top_and_rank(user_id, top_n=50):
    """Return (top_ids_with_scores, user_rank_1_based) from Redis if populated, else (None, None)."""
    r = get_redis_client()
    if r is None:
        return None, None
    try:
        total = r.zcard("ss:lb:scores")
        if not total:
            return None, None
        top_pairs = r.zrevrange("ss:lb:scores", 0, top_n - 1, withscores=True)
        rank_0 = r.zrevrank("ss:lb:scores", str(int(user_id))) if user_id else None
        rank_1 = (rank_0 + 1) if rank_0 is not None else None
        return top_pairs, rank_1
    except Exception:
        return None, None
