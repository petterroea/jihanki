import os

from redis import Redis

REDIS_HOST = os.environ.get("REDIS_HOST", "redis")

redis_connection = Redis(REDIS_HOST)

# RQ retains failed jobs with their original arguments, which can include secrets.
FAILURE_TTL = 24 * 60 * 60
