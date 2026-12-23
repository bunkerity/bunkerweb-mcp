"""Caching layer for read-only BunkerWeb API operations."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aiocache import Cache
from aiocache.serializers import JsonSerializer

from .metrics import cache_hits_total, cache_misses_total

# Initialize in-memory cache with JSON serialization
cache = Cache(Cache.MEMORY, serializer=JsonSerializer())


# Cache TTL configuration (in seconds)
CACHE_TTL = {
    "list_services": 300,  # 5 minutes
    "get_service": 300,  # 5 minutes
    "get_global_config": 600,  # 10 minutes
    "list_instances": 60,  # 1 minute
    "get_instance": 60,  # 1 minute
    "list_bans": 30,  # 30 seconds
}

# Both series exist before the first call, so a hit ratio reads 0 instead of "no data".
for _cache_type in CACHE_TTL:
    cache_hits_total.labels(cache_type=_cache_type)
    cache_misses_total.labels(cache_type=_cache_type)


async def get_cached(
    key: str,
    ttl: int,
    fetch_func: Callable[[], Any],
) -> Any:
    """Get value from cache or fetch and cache it.

    Args:
        key: Cache key, starting with a ``CACHE_TTL`` key and a colon when it has arguments
        ttl: Time-to-live in seconds
        fetch_func: Async function to fetch data on cache miss

    Returns:
        Cached or freshly fetched value
    """
    cache_type = key.partition(":")[0]
    cached = await cache.get(key)
    if cached is not None:
        cache_hits_total.labels(cache_type=cache_type).inc()
        return cached

    cache_misses_total.labels(cache_type=cache_type).inc()
    value = await fetch_func()
    await cache.set(key, value, ttl=ttl)
    return value


async def invalidate_cache(pattern: str) -> None:
    """Invalidate cache entries matching the pattern.

    Args:
        pattern: Cache key pattern to invalidate (supports wildcards)
    """
    # Note: aiocache in-memory backend doesn't support pattern deletion
    # For simplicity, we clear the entire cache on mutations
    await cache.clear()
