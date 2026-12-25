import os

from redis import Redis

REDIS_HOST = os.environ.get("REDIS_HOST", "redis")

redis_connection = Redis(REDIS_HOST)


def failure_ttl() -> int:
    """Return RQ's failed job retention in seconds."""
    hours = os.environ.get("FAILURE_TTL_HOURS", "24")
    if not hours.isdecimal() or int(hours) < 1:
        raise ValueError("FAILURE_TTL_HOURS must be a positive integer")
    return int(hours) * 3600
