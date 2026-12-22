"""The router with a real Redis: which model is asked, after what happened to earlier requests."""

import asyncio
import time
from collections import Counter

import pytest
from redis.asyncio import Redis
from starlette.datastructures import Headers

import common.db
import gateway.router
from common.errors import GatewayError
from common.providers.base import FailureKind
from common.schemas import ChatRequest
from common.trace import new_trace
from gateway import breaker
from gateway.auth import Caller
from gateway.router import Call, Router
from tests.unit.test_gateway_fakes import (
    HELLO,
    KEY_ROW,
    WORKS,
    FakeAdapter,
    fail,
    make_router,
    model,
    say,
)

pytestmark = pytest.mark.integration

LIMITED, BROKEN, SLOW = FailureKind.RATE_LIMITED, FailureKind.RETRYABLE, FailureKind.TIMEOUT
PAUSE_S = 0.3


@pytest.fixture(autouse=True)
def short_times(monkeypatch):
    monkeypatch.setattr(breaker, "PAUSE_S", PAUSE_S)
    monkeypatch.setattr(gateway.router, "RETRY_WAIT_S", (0, 0))


def make_call(chaos: str = "", team_id: int = 1, **fields) -> Call:
    req = ChatRequest(**{"messages": HELLO, **fields})
    caller = Caller(**{**KEY_ROW, "team_id": team_id})
    headers = Headers({"X-Tomato-Chaos": f"fail-provider={chaos}"} if chaos else {})
    return Call(req, caller, headers, new_trace(team_id=team_id))


async def ask(router: Router, *args, **fields) -> list[str]:
    """One whole request, as main.py does it. Returns the models that were asked, in order."""
    call = make_call(*args, **fields)
    answer = None
    try:
        answer = await router.answer(call, whole=True)
    finally:
        await router.record(call.trace, answer)
    return [attempt.model for attempt in call.trace.attempts if attempt.outcome != "chaos"]


# ---------------------------------------------------------------- breakers


async def test_a_dead_provider_is_left_alone_and_comes_back(redis, monkeypatch):
    # Without this, the pause of its only model would hide what the breaker does.
    monkeypatch.setattr(breaker, "MODEL_PAUSE_S", 0)
    groq = FakeAdapter("groq", fail(BROKEN))
    router = make_router(groq, FakeAdapter("nvidia", *WORKS), redis=redis)
    for _ in range(3):
        await redis.delete("cool:groq/one")
        assert await ask(router) == ["groq/one", "groq/one", "nvidia/one"]
    await redis.delete("cool:groq/one")
    assert await ask(router) == ["nvidia/one"]

    groq.steps = WORKS
    assert await ask(router) == ["nvidia/one"]  # nobody asks before the pause is over
    await asyncio.sleep(PAUSE_S)
    assert await ask(router) == ["groq/one"]
    assert not await redis.exists("cb:groq")


async def test_two_requests_after_the_pause_and_only_one_reaches_the_provider(redis):
    groq = FakeAdapter("groq", 0.05, *WORKS)
    router = make_router(groq, FakeAdapter("nvidia", *WORKS), redis=redis)
    await redis.hset("cb:groq", mapping={"state": "open", "until": 0, "pause": 30})
    asked = await asyncio.gather(ask(router), ask(router, team_id=2))
    assert sorted(asked) == [["groq/one"], ["nvidia/one"]]


async def test_a_caller_who_hangs_up_during_the_test_does_not_block_it(redis):
    groq = FakeAdapter("groq", 30)
    router = make_router(groq, FakeAdapter("nvidia", *WORKS), redis=redis)
    await redis.hset("cb:groq", mapping={"state": "open", "until": 0, "pause": 30})
    call = make_call()
    request = asyncio.create_task(router.answer(call, whole=True))
    await asyncio.sleep(0.1)
    assert len(groq.requests) == 1
    assert await ask(router) == ["nvidia/one"]
    request.cancel()
    await asyncio.wait([request])
    await router.record(call.trace, None)

    groq.steps = WORKS
    assert await ask(router) == ["groq/one"]


async def test_an_open_breaker_never_removes_the_only_provider_that_works(redis):
    """R2: chaos fails each provider in turn, which opens every breaker of the team."""
    router = make_router(FakeAdapter("groq", *WORKS), FakeAdapter("nvidia", *WORKS), redis=redis)
    for victim, other in (("groq", "nvidia/one"), ("nvidia", "groq/one")) * 2:
        for _ in range(6):
            assert await ask(router, victim) == [other]


async def test_chaos_opens_the_breaker_of_its_team_only(redis):
    """R3"""
    router = make_router(FakeAdapter("groq", *WORKS), FakeAdapter("nvidia", *WORKS), redis=redis)
    for _ in range(5):
        await ask(router, "groq", team_id=1)
    assert await redis.hget("cb:1:groq", "state") == "open"
    assert not await redis.exists("cb:groq")
    assert await ask(router, team_id=1) == ["nvidia/one"]
    assert await ask(router, team_id=2) == ["groq/one"]

    await asyncio.sleep(PAUSE_S)
    assert await ask(router, team_id=1) == ["groq/one"]  # the test, which works
    assert not await redis.exists("cb:1:groq")


async def test_more_chaos_after_the_pause_makes_it_longer(redis):
    router = make_router(FakeAdapter("groq", *WORKS), FakeAdapter("nvidia", *WORKS), redis=redis)
    for _ in range(5):
        await ask(router, "groq")
    await asyncio.sleep(PAUSE_S)
    await ask(router, "groq")
    assert float(await redis.hget("cb:1:groq", "pause")) == pytest.approx(2 * PAUSE_S)
    assert await ask(router) == ["nvidia/one"]


@pytest.mark.parametrize("kind", [FailureKind.UNAVAILABLE, FailureKind.CLIENT_ERROR])
async def test_a_bad_request_or_a_bad_key_never_opens_a_breaker(redis, kind):
    router = make_router(FakeAdapter("groq", fail(kind)), redis=redis)
    for _ in range(8):
        with pytest.raises(GatewayError):
            await ask(router)
    assert await redis.keys("c*") == []


async def test_a_stream_that_breaks_half_way_is_a_failure(redis):
    router = make_router(FakeAdapter("groq", say("hel"), fail(BROKEN)), redis=redis)
    for _ in range(5):
        call = make_call()
        answer = await router.answer(call, whole=False)
        with pytest.raises(Exception, match="retryable"):
            await answer.read_to_end()
        await router.record(call.trace, answer)
    assert await redis.hget("cb:groq", "state") == "open"


# ---------------------------------------------------------------- pauses per model


async def test_others_learn_of_a_failure_while_the_next_answer_still_runs(redis):
    """The reason to report failures at once: a stream can run for a minute, and all that time
    everybody else would run into the same dead provider."""
    router = make_router(
        FakeAdapter("groq", fail(LIMITED, retry_after_s=9)),
        FakeAdapter("nvidia", *WORKS),
        redis=redis,
    )
    call = make_call()
    running = await router.answer(call, whole=False)
    assert running.model.id == "nvidia/one"
    assert await ask(router) == ["nvidia/one"]
    assert 8 <= await redis.ttl("cool:groq/one") <= 9
    await running.aclose()


async def test_a_429_pauses_the_model_and_not_its_provider(redis):
    groq = FakeAdapter("groq", by_model={"1": [fail(LIMITED)], "2": WORKS})
    router = make_router(groq, models=[model("groq/1"), model("groq/2")], redis=redis)
    assert await ask(router) == ["groq/1", "groq/2"]
    assert await ask(router) == ["groq/2"]
    assert 28 <= await redis.ttl("cool:groq/1") <= 30


async def test_a_5xx_pauses_only_when_the_second_try_fails_too(redis):
    groq = FakeAdapter("groq", fail(BROKEN))
    router = make_router(groq, FakeAdapter("nvidia", *WORKS), redis=redis)
    call = make_call()
    request = asyncio.create_task(router.answer(call, whole=True))
    await request
    assert [attempt.model for attempt in call.trace.attempts][:2] == ["groq/one"] * 2
    assert await redis.get("cool:groq/one") == "retryable"

    await redis.flushdb()
    broken = FakeAdapter("groq", fail(BROKEN))
    router = make_router(FakeAdapter("gemini", fail(BROKEN)), broken, redis=redis)
    with pytest.raises(GatewayError):
        await ask(router)  # gemini takes the only second try, so groq fails once
    assert await redis.keys("cool:*") == ["cool:gemini/one"]


async def test_a_slow_model_does_not_open_the_breaker_of_its_provider(redis):
    """R27, as measured on 22 Dec: one Gemini model timed out while the other one answered."""
    models = [model("gemini/slow"), model("gemini/works"), model("groq/one")]
    gemini = FakeAdapter("gemini", by_model={"slow": [fail(SLOW)], "works": WORKS})
    router = make_router(gemini, FakeAdapter("groq", *WORKS), models=models, redis=redis)
    asked = Counter()
    for _ in range(10):
        asked.update(await ask(router, "groq"))
    assert asked == {"gemini/slow": 1, "gemini/works": 10}
    assert await redis.hget("cb:gemini", "state") is None


async def test_when_a_slow_model_does_open_it_the_others_still_go_first(redis):
    """R27 again: many requests at the same moment all run into the slow model."""
    models = [model("gemini/slow"), model("gemini/works"), model("groq/one")]
    gemini = FakeAdapter("gemini", by_model={"slow": [0.05, fail(SLOW)], "works": WORKS})
    router = make_router(gemini, FakeAdapter("groq", *WORKS), models=models, redis=redis)
    await asyncio.gather(*(ask(router) for _ in range(5)))
    assert await redis.hget("cb:gemini", "state") == "open"
    assert await ask(router, "groq") == ["gemini/works"]


async def test_a_named_model_stays_first_unless_its_provider_is_really_down(redis):
    groq = FakeAdapter("groq", *WORKS)
    router = make_router(groq, FakeAdapter("nvidia", *WORKS), redis=redis)
    is_open = {"state": "open", "until": 10**12, "pause": 30}
    await redis.hset("cb:1:groq", mapping=is_open)  # only the chaos tests of this team
    assert await ask(router) == ["nvidia/one"]
    assert await ask(router, model="groq/one") == ["groq/one"]
    await redis.hset("cb:groq", mapping=is_open)
    assert await ask(router, model="groq/one") == ["nvidia/one"]
    await redis.delete("cb:groq")
    await redis.set("cool:groq/one", "timeout")
    assert await ask(router, model="groq/one") == ["nvidia/one"]


# ---------------------------------------------------------------- quota


async def test_a_model_without_quota_is_skipped_and_costs_no_attempt(redis):
    """R1"""
    models = [model(f"groq/{number}", rpm_limit=1) for number in range(6)]
    groq = FakeAdapter("groq", *WORKS)
    router = make_router(groq, models=models, redis=redis)
    for number in range(6):
        assert await ask(router) == [f"groq/{number}"]
    with pytest.raises(GatewayError) as caught:
        await ask(router)
    assert (caught.value.status, caught.value.code) == (429, "rate_limit_exceeded")
    assert 0 < int(caught.value.headers["retry-after"]) <= 65
    assert len(groq.requests) == 6


async def test_parallel_requests_never_send_more_than_the_quota(redis):
    groq = FakeAdapter("groq", *WORKS)
    models = [model("groq/one", rpm_limit=5), model("nvidia/one")]
    router = make_router(groq, FakeAdapter("nvidia", *WORKS), models=models, redis=redis)
    asked = await asyncio.gather(*(ask(router) for _ in range(30)))
    assert len(groq.requests) == 5
    assert Counter(first for first, *_ in asked) == {"groq/one": 5, "nvidia/one": 25}


async def test_the_second_try_counts_as_a_request_too(redis):
    groq = FakeAdapter("groq", fail(BROKEN))
    models = [model("groq/one", rpm_limit=1), model("nvidia/one")]
    router = make_router(groq, FakeAdapter("nvidia", *WORKS), models=models, redis=redis)
    assert await ask(router) == ["groq/one", "nvidia/one"]


async def test_half_of_the_day_is_kept_in_reserve(redis):
    models = [model("groq/one", rpd_limit=4), model("nvidia/one", rpd_limit=100)]
    adapters = FakeAdapter("groq", *WORKS), FakeAdapter("nvidia", *WORKS)
    router = make_router(*adapters, models=models, redis=redis)
    asked = [(await ask(router))[0] for _ in range(5)]
    assert asked == ["groq/one"] * 2 + ["nvidia/one"] * 3
    assert await ask(router, "nvidia") == ["groq/one"]  # this is what the reserve is for


async def test_limits_can_be_switched_off(redis):
    models = [model("groq/one", rpm_limit=0)]
    router = make_router(
        FakeAdapter("groq", *WORKS), models=models, redis=redis, free_tier_limits=False
    )
    assert await ask(router) == ["groq/one"]


# ---------------------------------------------------------------- speed


async def test_the_policy_fastest_follows_what_was_measured(redis):
    slow, quick = FakeAdapter("groq", 0.1, *WORKS), FakeAdapter("nvidia", 0.01, *WORKS)
    router = make_router(slow, quick, redis=redis)
    for name in ("groq/one", "nvidia/one"):
        await ask(router, model=name)
    speeds = [
        float(speed) for speed in await redis.mget("lat:groq:groq/one", "lat:nvidia:nvidia/one")
    ]
    assert speeds[0] > 90 > speeds[1]

    call = make_call()
    call.caller = Caller(**{**KEY_ROW, "routing_policy": "fastest"})
    assert (await router.answer(call, whole=True)).model.id == "nvidia/one"
    assert await ask(router) == ["groq/one"]  # both cost the same, so "cheapest" goes by name


# ---------------------------------------------------------------- found in the review of wave 2


async def test_callers_who_give_up_early_still_move_a_silent_provider_to_the_back(redis):
    """With a limit shorter than ours, all of them would run into the provider that hangs."""
    slow = model("groq/one", first_byte_timeout_s=0.4)
    models = [slow, model("nvidia/one")]
    router = make_router(
        FakeAdapter("groq", 30), FakeAdapter("nvidia", *WORKS), models=models, redis=redis
    )

    async def ask_for(seconds: float) -> None:
        call = make_call()
        try:
            await asyncio.wait_for(router.answer(call, whole=True), seconds)
        except TimeoutError:
            await router.record(call.trace, None)

    await ask_for(0.05)  # that is no reason to think anything
    assert not await redis.exists("cool:groq/one")
    await ask_for(0.3)
    assert await redis.get("cool:groq/one") == "timeout"
    assert not await redis.hexists("cb:groq", "failed")
    assert await ask(router) == ["nvidia/one"]


async def test_a_dead_provider_with_many_models_does_not_take_all_attempts(redis):
    """Groq's breaker is open, the models of the others are paused, and only the last one works."""
    models = [model(f"groq/{n}") for n in range(4)] + [model("gemini/one"), model("nvidia/one")]
    router = make_router(
        FakeAdapter("groq", fail(BROKEN)),
        FakeAdapter("gemini", fail(BROKEN)),
        FakeAdapter("nvidia", *WORKS),
        models=models,
        redis=redis,
    )
    await redis.hset("cb:groq", mapping={"state": "open", "until": 10**12, "pause": 30})
    await redis.mset({"cool:gemini/one": "timeout", "cool:nvidia/one": "timeout"})
    assert (await ask(router))[-1] == "nvidia/one"


@pytest.mark.parametrize("first", [fail(FailureKind.UNAVAILABLE), "no quota"])
async def test_a_test_without_a_result_is_given_back_before_the_answer(redis, first):
    models = [model("groq/one", rpm_limit=0 if first == "no quota" else 9), model("nvidia/one")]
    groq = FakeAdapter("groq", first)
    router = make_router(groq, FakeAdapter("nvidia", *WORKS), models=models, redis=redis)
    if first == "no quota":  # it went between looking and asking
        look = router._memory.look

        async def look_too_early(*args):
            seen = await look(*args)
            seen.no_quota_for_s.clear()
            return seen

        router._memory.look = look_too_early
    await redis.hset("cb:groq", mapping={"state": "open", "until": 0, "pause": 30})
    call = make_call()
    running = await router.answer(call, whole=False)
    assert running.model.id == "nvidia/one"
    assert await redis.hget("cb:groq", "state") == "open"  # and not half_open
    assert float(await redis.hget("cb:groq", "until")) <= time.time()
    await running.aclose()


async def test_a_redis_that_hangs_is_waited_for_once_and_not_at_every_attempt(monkeypatch):
    monkeypatch.setattr(common.db, "REDIS_TIMEOUT_S", 0.5)

    async def never_answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        writer.close()

    async with await asyncio.start_server(never_answer, "127.0.0.1", 0) as silent:
        port = silent.sockets[0].getsockname()[1]
        async with Redis(host="127.0.0.1", port=port) as client:
            dead = [FakeAdapter(name, fail(LIMITED)) for name in ("gemini", "groq", "nvidia")]
            router = make_router(*dead, FakeAdapter("works", *WORKS), redis=client)
            started = time.perf_counter()
            await router.answer(make_call(), whole=True)
            assert time.perf_counter() - started < 0.9
