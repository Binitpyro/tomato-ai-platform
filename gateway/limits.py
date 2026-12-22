"""Requests per minute: at most N accepted requests in any 60 seconds."""

import math
import secrets

from redis.asyncio import Redis

from common.db import redis_or_none
from common.errors import GatewayError

WINDOW_S = 60

# Redis runs a script in one piece, so nobody gets in between counting and adding. Its own clock
# is the only one that counts, because two gateways never agree on the time.
#
# KEYS: the accepted requests of the last minute, a sorted set with the time as the score.
# ARGV: the limit, the window in milliseconds, a name for this request.
# Returns: accepted or not, requests left, ms until all are back, ms until the next one is free.
SLIDING_WINDOW = """
local limit, window = tonumber(ARGV[1]), tonumber(ARGV[2])
local time = redis.call('TIME')
local now = time[1] * 1000 + math.floor(time[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, now - window)
local used = redis.call('ZCARD', KEYS[1])
if used < limit then
  redis.call('ZADD', KEYS[1], now, ARGV[3])
  redis.call('PEXPIRE', KEYS[1], window)
  return {1, limit - used - 1, window, 0}
end
-- Refused, and not added. The next one is free when the request at this place has left the
-- window. There is none when the limit is 0; the answer is then a full window.
local place = used - limit
local leaves = redis.call('ZRANGE', KEYS[1], place, place, 'WITHSCORES')[2] or now
local newest = redis.call('ZRANGE', KEYS[1], -1, -1, 'WITHSCORES')[2] or now
return {0, 0, newest + window - now, leaves + window - now}
"""


async def count_request(redis: Redis, key: str, limit: int, rule: str) -> dict[str, str]:
    """Count one request, or refuse it with a 429 that quotes the rule.

    Returns the headers that tell the caller how much is left. Without Redis there are none, and
    no limit either.
    """
    window_ms, name = int(WINDOW_S * 1000), secrets.token_hex(8)
    result = await redis_or_none(redis.eval(SLIDING_WINDOW, 1, key, limit, window_ms, name))
    if result is None:
        return {}
    accepted, left, reset_ms, wait_ms = result
    headers = {
        "x-ratelimit-limit-requests": str(limit),
        "x-ratelimit-remaining-requests": str(left),
        "x-ratelimit-reset-requests": f"{reset_ms / 1000:g}s",  # OpenAI writes "59.5s" too
    }
    if accepted:
        return headers
    wait_s = math.ceil(wait_ms / 1000)
    message = f"Rate limit reached: {rule}. Try again in {wait_s} seconds."
    raise GatewayError("rate_limit_exceeded", message, headers | {"retry-after": str(wait_s)})
