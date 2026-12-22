"""The scripts that run inside Redis: breakers, quota and speed.

Real pauses are 30 s and longer, so the tests shorten them. Redis's own clock decides, as always.
"""

import asyncio
import logging

import pytest
from redis.asyncio import Redis

from common.trace import TraceEvent, new_trace
from gateway import breaker
from gateway.breaker import Memory
from tests.unit.test_gateway_fakes import model

pytestmark = pytest.mark.integration

GROQ = model("groq/one")
BREAKER = "cb:groq"
TEAM, OTHER_TEAM = 1, 2
PAUSE_S = 0.3


@pytest.fixture
def memory(redis, monkeypatch) -> Memory:
    monkeypatch.setattr(breaker, "PAUSE_S", PAUSE_S)
    monkeypatch.setattr(breaker, "LONGEST_PAUSE_S", 3 * PAUSE_S)
    return Memory(redis, free_tier_limits=True)


async def learn(memory: Memory, *results: str, key: str = BREAKER, who: TraceEvent | None = None):
    for result in results:
        await memory.report(who or new_trace(team_id=TEAM), {key: result})


async def state(memory: Memory, team: int = TEAM) -> str:
    seen = await memory.look(new_trace(team_id=team), [GROQ])
    return "open" if seen.open else "due" if seen.due else "closed"


async def opened(memory: Memory, key: str = BREAKER) -> None:
    await learn(memory, *["failed"] * 5, key=key)
    assert await state(memory) == "open"


async def won_test(memory: Memory) -> TraceEvent:
    """Wait for the end of the pause and win the test."""
    await asyncio.sleep(PAUSE_S)
    assert await state(memory) == "due"
    prober = new_trace(team_id=TEAM)
    assert await memory.may_test(prober, "groq")
    return prober


# ---------------------------------------------------------------- closed to open


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ("FFFF", "closed"),
        ("FFFFF", "open"),
        ("oooooooooooFFFFF", "open"),  # in a row counts, whatever came before
        ("FFFFoFFFF", "open"),  # 8 of 9 calls failed
        ("oFoF", "closed"),  # half, but fewer than 5 calls
        ("oFoFF", "open"),
        ("ooFoF", "closed"),
        ("ooooFFFF", "open"),
        ("oooooFFFF", "closed"),
    ],
)
async def test_what_opens_a_breaker(memory, results, expected):
    names = {"o": "ok", "F": "failed"}
    await learn(memory, *[names[result] for result in results])
    assert await state(memory) == expected


async def test_the_share_of_failures_is_counted_for_one_window_only(memory, monkeypatch):
    monkeypatch.setattr(breaker, "WINDOW_S", 0.2)
    await learn(memory, "failed", "failed", "ok", "failed")
    await asyncio.sleep(0.25)
    await learn(memory, "ok", "failed")
    assert await state(memory) == "closed"


async def test_failures_in_a_row_count_across_windows(memory, monkeypatch):
    """After a pause of 30 s a dead provider gets one or two requests, so no window ever holds 5."""
    monkeypatch.setattr(breaker, "WINDOW_S", 0.05)
    for _ in range(5):
        await learn(memory, "failed")
        await asyncio.sleep(0.06)
    assert await state(memory) != "closed"


# ---------------------------------------------------------------- open, and the test after it


async def test_of_many_simultaneous_requests_exactly_one_may_test(memory, redis):
    await opened(memory)
    await asyncio.sleep(PAUSE_S)
    # Each of them has its own connection, as if they came from several workers.
    asks = [memory.may_test(new_trace(team_id=team), "groq") for team in range(20)]
    assert sorted(await asyncio.gather(*asks)) == [False] * 19 + [True]
    assert await state(memory) == "open"  # for everybody else
    assert await redis.hget(BREAKER, "state") == "half_open"


async def test_success_closes_and_forgets_everything(memory, redis):
    await opened(memory)
    await learn(memory, "ok", who=await won_test(memory))
    assert await state(memory) == "closed"
    assert not await redis.exists(BREAKER)


async def test_each_failed_test_doubles_the_pause_up_to_a_limit(memory, redis):
    await opened(memory)
    pauses = []
    for _ in range(3):
        await redis.hset(BREAKER, "until", 0)  # the pause is over
        prober = new_trace(team_id=TEAM)
        assert await memory.may_test(prober, "groq")
        await learn(memory, "failed", who=prober)
        assert await state(memory) == "open"
        now, micros = await redis.time()
        pause, until = await redis.hmget(BREAKER, "pause", "until")
        assert float(until) - (now + micros / 1e6) == pytest.approx(float(pause), abs=0.1)
        pauses.append(float(pause))
    assert pauses == pytest.approx([2 * PAUSE_S, 3 * PAUSE_S, 3 * PAUSE_S])


async def test_a_test_that_nobody_finishes_does_not_block_the_breaker(memory, monkeypatch):
    """The worker that ran it was killed."""
    monkeypatch.setattr(breaker, "PROBE_S", 0.2)
    await opened(memory)
    dead = await won_test(memory)
    assert await state(memory) == "open"
    await asyncio.sleep(0.2)
    assert await state(memory) == "due"
    second = new_trace(team_id=TEAM)
    assert await memory.may_test(second, "groq")
    await learn(memory, "ok", who=dead)  # too late: the test belongs to somebody else
    assert await state(memory) == "open"
    await learn(memory, "ok", who=second)
    assert await state(memory) == "closed"


async def test_a_test_without_a_result_is_given_back_at_once(memory, redis):
    """Its caller hung up. The next request may test, and the pause does not grow."""
    await opened(memory)
    await learn(memory, "unknown", who=await won_test(memory))
    assert await state(memory) == "due"
    assert float(await redis.hget(BREAKER, "pause")) == PAUSE_S


async def test_late_answers_to_old_requests_change_nothing(memory, redis):
    await opened(memory)
    before = await redis.hgetall(BREAKER)
    await learn(memory, "ok", "failed", "unknown")
    assert await redis.hgetall(BREAKER) == before


async def test_a_failure_after_the_pause_counts_as_a_failed_test(memory, redis):
    """A request with the chaos header never asks the provider, so it cannot win the test."""
    await opened(memory)
    await asyncio.sleep(PAUSE_S)
    await learn(memory, "failed")
    assert await state(memory) == "open"
    assert float(await redis.hget(BREAKER, "pause")) == pytest.approx(2 * PAUSE_S)


async def test_the_breaker_of_one_team_does_not_concern_another(memory, redis):
    await learn(memory, *["failed"] * 5, key=f"cb:{TEAM}:groq")
    assert await state(memory, TEAM) == "open"
    assert await state(memory, OTHER_TEAM) == "closed"
    assert await redis.keys("cb:*") == [f"cb:{TEAM}:groq"]


async def test_when_both_breakers_are_open_both_must_allow_the_test(memory, redis):
    await opened(memory)
    await learn(memory, *["failed"] * 5, key=f"cb:{TEAM}:groq")
    await redis.hset(f"cb:{TEAM}:groq", "until", 0)
    assert await state(memory, TEAM) == "open"  # the provider's own pause is not over
    await redis.hset(BREAKER, "until", 0)
    assert await state(memory, TEAM) == "due"
    prober = new_trace(team_id=TEAM)
    assert await memory.may_test(prober, "groq")
    await memory.report(prober, {BREAKER: "ok", f"cb:{TEAM}:groq": "ok"})
    assert await state(memory, TEAM) == "closed"


async def test_every_change_is_one_line_in_the_log(memory, caplog):
    caplog.set_level(logging.WARNING, "gateway.breaker")
    await opened(memory)
    await learn(memory, "ok", who=await won_test(memory))
    await learn(memory, "ok", "failed", "ok")
    states = [record.getMessage() for record in caplog.records]
    assert states == [f"Breaker cb:groq is now {name}" for name in ("open", "half_open", "closed")]


# ---------------------------------------------------------------- speed and pauses


async def test_the_speed_is_a_moving_average(memory, redis):
    for first_text_ms in (100, 200, 200):
        await memory.report(new_trace(team_id=TEAM), {BREAKER: "ok"}, GROQ, None, first_text_ms)
    seen = await memory.look(new_trace(team_id=TEAM), [GROQ, model("groq/new")])
    assert seen.first_text_ms == {"groq/one": pytest.approx(136)}  # 100, then 120, then 136
    assert 3500 < await redis.ttl("lat:groq:groq/one") <= 3600


async def test_a_pause_ends_by_itself(memory, redis):
    await memory.report(new_trace(team_id=TEAM), {BREAKER: "failed"}, GROQ, ("rate_limited", 0.4))
    assert (await memory.look(new_trace(team_id=TEAM), [GROQ])).paused == {"groq/one"}
    assert await redis.get("cool:groq/one") == "rate_limited"
    assert 0 < await redis.pttl("cool:groq/one") <= 1000  # whole seconds, never less than named


# ---------------------------------------------------------------- quota


async def test_parallel_requests_cannot_pass_the_limit(memory, redis):
    limited = model("groq/one", rpm_limit=10, rpd_limit=100)
    waits = await asyncio.gather(*(memory.count_request(limited) for _ in range(60)))
    assert waits.count(0) == 10
    assert all(0 < wait <= 65 for wait in waits if wait)
    # A refused request is not counted, or the model would never recover under load.
    assert sum(map(int, await redis.hvals("quota:groq/one:day"))) == 10


async def fill(redis: Redis, key: str, slice_s: int, age_s: float, requests: int) -> None:
    now, _ = await redis.time()
    await redis.hincrby(key, int((now - age_s) // slice_s), requests)


async def test_the_minute_slides(memory, redis):
    limited = model("groq/one", rpm_limit=10)
    await fill(redis, "quota:groq/one:minute", 5, age_s=30, requests=10)
    assert 25 <= await memory.count_request(limited) <= 36
    await redis.delete("quota:groq/one:minute")
    await fill(redis, "quota:groq/one:minute", 5, age_s=70, requests=10)
    assert await memory.count_request(limited) == 0


async def test_the_day_is_the_last_24_hours(memory, redis):
    """Not a calendar day: every provider's day starts at another time."""
    limited = model("groq/one", rpd_limit=100)
    await fill(redis, "quota:groq/one:day", 3600, age_s=23 * 3600, requests=60)
    await fill(redis, "quota:groq/one:day", 3600, age_s=1, requests=40)
    assert 1800 <= await memory.count_request(limited) <= 2 * 3600
    await redis.delete("quota:groq/one:day")
    await fill(redis, "quota:groq/one:day", 3600, age_s=26 * 3600, requests=100)
    assert await memory.count_request(limited) == 0
    assert await redis.hvals("quota:groq/one:day") == ["1"]  # the old hour is gone


async def test_looking_does_not_count_and_sees_what_is_left(memory, redis):
    models = [
        model("a/empty", rpm_limit=5, rpd_limit=100),
        model("a/half", rpm_limit=5, rpd_limit=100),
        model("a/fresh", rpm_limit=5, rpd_limit=100),
        model("a/free"),
    ]
    await fill(redis, "quota:a/empty:day", 3600, age_s=1, requests=100)
    await fill(redis, "quota:a/half:day", 3600, age_s=1, requests=70)
    await fill(redis, "quota:a/fresh:day", 3600, age_s=1, requests=49)
    before = await redis.hgetall("quota:a/fresh:day")
    seen = await memory.look(new_trace(team_id=TEAM), models)
    assert list(seen.no_quota_for_s) == ["a/empty"]
    assert seen.low_quota == {"a/half": 30}
    assert await redis.hgetall("quota:a/fresh:day") == before


async def test_a_limit_of_zero_refuses_everything(memory):
    assert await memory.count_request(model("a/off", rpm_limit=0)) > 0


async def test_without_free_tier_limits_nothing_is_counted(redis):
    memory = Memory(redis, free_tier_limits=False)
    assert await memory.count_request(model("groq/one", rpm_limit=0)) == 0
    assert await redis.keys("quota:*") == []
