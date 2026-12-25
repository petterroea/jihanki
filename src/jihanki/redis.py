import os

from redis import Redis

REDIS_HOST = os.environ.get("REDIS_HOST", "redis")

redis_connection = Redis(REDIS_HOST)
