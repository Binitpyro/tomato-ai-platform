"""What the router remembers about providers: circuit breakers, pauses, free quota and speed.

All of it is in Redis, so both workers of the gateway agree. The scripts run inside Redis, where
nothing can come between their steps, and they use its clock, so nobody disagrees about the time.

A breaker is closed as long as its provider works. Many failures open it: requests then ask the
provider last. After a pause exactly one request may test the provider (half_open). If that works,
the breaker is closed again, and if not, the next pause is twice as long.
"""

import logging
import math
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field

from redis.asyncio import Redis

from common.db import redis_or_none
from common.pricing import ModelInfo
from common.providers.base import FailureKind, ProviderError
from common.trace import TraceEvent

log = logging.getLogger(__name__)

# A breaker opens after this many failures in a row, and also when this many calls were made in one
# window and half of them failed.
ENOUGH_CALLS = 5
WINDOW_S = 30
PAUSE_S = 30
LONGEST_PAUSE_S = 300
# A test that takes longer is given to somebody else. No request can run for this long.
PROBE_S = 70
MODEL_PAUSE_S = 30
# Without news for this long, a breaker is closed and a speed unknown. A model that was slow once
# would otherwise never be tried again.
FORGET_S = 3600
# How much the latest answer counts in the moving average of a model's speed.
LATEST_WEIGHT = 0.2
NO_LIMIT = 10**9
DAY_S = 86400

NOW = """
local time = redis.call('TIME')
local now = time[1] + time[2] / 1000000
"""

# KEYS: breakers. ARGV: the id of the request that wants to test the providers, or '' to only look,
# and how long a test may take. Returns the state of each breaker, or 'due' when a test is allowed.
LOOK = f"""{NOW}
local states = {{}}
for i, key in ipairs(KEYS) do
    local breaker = redis.call('HMGET', key, 'state', 'until')
    if not breaker[1] then
        states[i] = 'closed'
    elseif now < tonumber(breaker[2]) then
        states[i] = 'open'  -- also while another request is testing
    elseif ARGV[1] == '' then
        states[i] = 'due'
    else
        redis.call('HSET', key, 'state', 'half_open', 'probe', ARGV[1], 'until', now + ARGV[2])
        states[i] = 'half_open'
    end
end
return states
"""

# KEYS: breakers. ARGV: the id of the request, the five numbers below, then what it learned about
# each provider: 'ok', 'failed' or 'unknown'. Returns the new state of each, or '' for no change.
REPORT = f"""{NOW}
local enough, window = tonumber(ARGV[2]), tonumber(ARGV[3])
local first_pause, longest_pause, forget = tonumber(ARGV[4]), tonumber(ARGV[5]), ARGV[6]
local changes = {{}}
for i, key in ipairs(KEYS) do
    local result, change = ARGV[6 + i], ''
    local breaker = redis.call('HMGET', key, 'state', 'until', 'pause', 'probe')
    local pause, ends = tonumber(breaker[3]), now
    local is_probe = breaker[4] == ARGV[1]

    if not breaker[1] and result ~= 'unknown' then  -- it is closed, so count
        local count = redis.call('HMGET', key, 'since', 'calls', 'failed', 'in_a_row')
        local since, calls = tonumber(count[1]) or now, tonumber(count[2]) or 0
        local failed, in_a_row = tonumber(count[3]) or 0, tonumber(count[4]) or 0
        if now - since > window then
            since, calls, failed = now, 0, 0
        end
        calls = calls + 1
        if result == 'ok' then
            in_a_row = 0
        else
            failed, in_a_row = failed + 1, in_a_row + 1
            if in_a_row >= enough or (calls >= enough and failed * 2 >= calls) then
                change, pause, ends = 'open', first_pause, now + first_pause
            end
        end
        redis.call('HSET', key, 'since', since, 'calls', calls, 'failed', failed,
            'in_a_row', in_a_row)
        redis.call('EXPIRE', key, forget)
    elseif is_probe and result == 'ok' then
        change = 'closed'
    elseif is_probe and result == 'unknown' then
        change = 'open'  -- its caller hung up, for example: the next request may test
    elseif breaker[1] and result == 'failed' and (is_probe or now >= tonumber(breaker[2])) then
        change, pause = 'open', math.min(pause * 2, longest_pause)
        ends = now + pause
    end  -- anything else is a late answer to an old request, which says nothing new

    if change == 'closed' then
        redis.call('DEL', key)
    elseif change == 'open' then
        redis.call('HDEL', key, 'probe')
        redis.call('HSET', key, 'state', 'open', 'until', ends, 'pause', pause)
        redis.call('EXPIRE', key, forget)
    end
    changes[i] = change
end
return changes
"""

# KEYS: the minute and the day of each model. ARGV: 1 to count a request now or 0 to only look, then
# both limits of each model. Returns for each model the seconds until it has quota (0 when it has
# some) and the requests of its last 24 hours.
#
# Time is cut into slices, one hash field each, of 5 seconds for the minute and an hour for the
# day. A slice counts until all of it is too old, so we wait up to one slice too long, and never
# too short.
QUOTA = f"""{NOW}
local function count(key, window, slice)
    local total, first_end = 0, now + window
    local slices = redis.call('HGETALL', key)
    for i = 1, #slices, 2 do
        local ends = (slices[i] + 1) * slice + window
        if ends <= now then
            redis.call('HDEL', key, slices[i])
        else
            total, first_end = total + slices[i + 1], math.min(first_end, ends)
        end
    end
    return total, math.ceil(first_end - now)
end

local function add(key, window, slice)
    redis.call('HINCRBY', key, math.floor(now / slice), 1)
    redis.call('EXPIRE', key, window + slice)
end

local answer = {{}}
for i = 1, #KEYS, 2 do
    local minute, minute_wait = count(KEYS[i], 60, 5)
    local day, day_wait = count(KEYS[i + 1], 86400, 3600)
    local wait = 0
    if minute >= tonumber(ARGV[i + 1]) then wait = minute_wait end
    if day >= tonumber(ARGV[i + 2]) then wait = math.max(wait, day_wait) end
    if wait == 0 and ARGV[1] == '1' then
        add(KEYS[i], 60, 5)
        add(KEYS[i + 1], 86400, 3600)
    end
    answer[i], answer[i + 1] = wait, day
end
return answer
"""

# KEYS: the average speed of a model. ARGV: the latest time, its weight, how long to remember.
AVERAGE = """
local old = tonumber(redis.call('GET', KEYS[1])) or ARGV[1]
redis.call('SET', KEYS[1], old + ARGV[2] * (ARGV[1] - old), 'EX', ARGV[3])
"""


@dataclass
class Seen:
    """What was known when a request came in. Empty without Redis: then everybody is asked."""

    open: set[str] = field(default_factory=set)  # providers that are down
    # Providers with real failures. The others in `open` failed only in this team's chaos tests.
    failing: set[str] = field(default_factory=set)
    due: set[str] = field(default_factory=set)  # providers that one request may test now
    paused: set[str] = field(default_factory=set)  # the rest is by model id
    first_text_ms: dict[str, float] = field(default_factory=dict)
    no_quota_for_s: dict[str, int] = field(default_factory=dict)
    low_quota: dict[str, int] = field(default_factory=dict)  # past half of the day: requests left


class Memory:
    def __init__(self, redis: Redis, free_tier_limits: bool) -> None:
        self._redis = redis
        self._free_tier_limits = free_tier_limits

    async def look(self, trace: TraceEvent, models: Collection[ModelInfo]) -> Seen:
        """Everything the router wants to know about these models, in one round trip."""
        if not models:
            return Seen()
        providers = sorted({model.provider for model in models})
        breakers = [f"cb:{name}" for name in providers]
        breakers += [f"cb:{trace.team_id}:{name}" for name in providers]
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.eval(LOOK, len(breakers), *breakers, "", PROBE_S)
            pipe.mget([f"cool:{model.id}" for model in models])
            pipe.mget([speed_key(model) for model in models])
            if self._free_tier_limits:
                pipe.eval(QUOTA, *quota_arguments(models, count=0))
            answers = await redis_or_none(pipe.execute())
        if answers is None:
            return Seen()
        states, pauses, speeds, *quota = answers
        seen = Seen()
        for name, own, for_team in zip(providers, states, states[len(providers) :], strict=False):
            if "open" in (own, for_team):
                seen.open.add(name)
            elif "due" in (own, for_team):
                seen.due.add(name)
            if own != "closed":
                seen.failing.add(name)
        for model, pause, speed in zip(models, pauses, speeds, strict=True):
            if pause:
                seen.paused.add(model.id)
            if speed:
                seen.first_text_ms[model.id] = float(speed)
        if quota:
            for model, wait_s, today in zip(models, quota[0][::2], quota[0][1::2], strict=True):
                if wait_s:
                    seen.no_quota_for_s[model.id] = wait_s
                elif model.rpd_limit and today * 2 >= model.rpd_limit:
                    seen.low_quota[model.id] = model.rpd_limit - today
        return seen

    async def may_test(self, trace: TraceEvent, provider: str) -> bool:
        """Whether this request is the one that tests a provider after the pause."""
        breakers = both_breakers(trace, provider)
        look = self._redis.eval(LOOK, len(breakers), *breakers, trace.trace_id, PROBE_S)
        states = await redis_or_none(look) or []
        log_changes(breakers, [state if state == "half_open" else "" for state in states])
        return "open" not in states

    async def count_request(self, model: ModelInfo) -> int:
        """Take one request from the quota of a model: 0, or the seconds until it has some."""
        if not self._free_tier_limits:
            return 0
        answer = await redis_or_none(self._redis.eval(QUOTA, *quota_arguments([model], count=1)))
        return answer[0] if answer else 0

    async def report(
        self,
        trace: TraceEvent,
        learned: dict[str, str],
        model: ModelInfo | None = None,
        pause: tuple[str, float] | None = None,
        first_text_ms: float | None = None,
        always_ask: bool = False,
    ) -> None:
        """Store what a request learned, in one round trip: about breakers and about its model.

        `always_ask`: see redis_or_none().
        """
        numbers = [ENOUGH_CALLS, WINDOW_S, PAUSE_S, LONGEST_PAUSE_S, FORGET_S]
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.eval(REPORT, len(learned), *learned, trace.trace_id, *numbers, *learned.values())
            if model and pause:
                reason, seconds = pause
                pipe.set(f"cool:{model.id}", reason, ex=max(1, math.ceil(seconds)))
            if model and first_text_ms:
                pipe.eval(AVERAGE, 1, speed_key(model), first_text_ms, LATEST_WEIGHT, FORGET_S)
            answers = await redis_or_none(pipe.execute(), always_ask)
        if answers:
            log_changes(learned, answers[0])


def pause_after(error: ProviderError, was_retry: bool = False) -> tuple[str, float] | None:
    """Why and for how long nobody should ask this model, or None. One 5xx alone is no reason."""
    if error.kind is FailureKind.RATE_LIMITED:
        named = error.retry_after_s or 0
        return error.kind.value, named if 0 < named <= DAY_S else MODEL_PAUSE_S
    if error.kind is FailureKind.TIMEOUT or (error.kind is FailureKind.RETRYABLE and was_retry):
        return error.kind.value, MODEL_PAUSE_S
    return None


def both_breakers(trace: TraceEvent, provider: str) -> list[str]:
    """The one for real failures, and the one for the chaos tests of this team."""
    return [f"cb:{provider}", f"cb:{trace.team_id}:{provider}"]


def speed_key(model: ModelInfo) -> str:
    return f"lat:{model.provider}:{model.id}"


def quota_arguments(models: Iterable[ModelInfo], count: int) -> list[str | int]:
    """What the QUOTA script gets: the number of keys, the keys, and the numbers."""
    keys, limits = [], []
    for model in models:
        keys += [f"quota:{model.id}:minute", f"quota:{model.id}:day"]
        for limit in (model.rpm_limit, model.rpd_limit):
            limits.append(NO_LIMIT if limit is None else limit)
    return [len(keys), *keys, count, *limits]


def log_changes(breakers: Iterable[str], states: Iterable[str]) -> None:
    for breaker, state in zip(breakers, states, strict=False):
        if state:
            log.warning("Breaker %s is now %s", breaker, state)
