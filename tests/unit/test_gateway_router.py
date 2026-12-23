"""Which model answers, and who takes over."""

import itertools
import time
from dataclasses import replace
from decimal import Decimal

import anyio
import pytest
from starlette.datastructures import Headers
from test_gateway_fakes import (
    EMPTY,
    HELLO,
    KEY_ROW,
    TOOL,
    WORKS,
    FakeAdapter,
    call_tool,
    count,
    fail,
    make_router,
    model,
    say,
)

import gateway.router
from common.errors import GatewayError
from common.providers.base import FailureKind, ProviderError
from common.schemas import ChatChunk, ChatRequest, ChunkChoice, Delta
from common.trace import new_trace
from gateway.auth import BUILT_IN_ROUTES, Caller, Route
from gateway.breaker import Seen
from gateway.router import Call, Router, chaos_providers, in_order
from gateway.stream import ProviderAnswer, prompt_tokens

LIMITED = FailureKind.RATE_LIMITED
BROKEN = FailureKind.RETRYABLE


class FailsFirst(FakeAdapter):
    """Raises an error on its first call and works afterwards."""

    async def stream(self, req: ChatRequest):
        if self.requests:
            self.steps = WORKS
        async for chunk in super().stream(req):
            yield chunk


def make_call(chaos: str | None = None, **fields) -> Call:
    req = ChatRequest(**{"messages": HELLO, **fields})
    headers = Headers({"X-Tomato-Chaos": chaos} if chaos else {})
    return Call(req, Caller(**KEY_ROW), headers, new_trace(team_id=KEY_ROW["team_id"]))


def names(router: Router, chaos: str | None = None, **fields) -> list[str]:
    call = make_call(chaos, **fields)
    return [m.id for m in in_order(call, router.able(call), Seen())]


def outcomes(call: Call) -> list[tuple[str, str]]:
    return [(attempt.provider, attempt.outcome) for attempt in call.trace.attempts]


async def failure(router: Router, call: Call, whole: bool = True) -> GatewayError:
    with pytest.raises(GatewayError) as caught:
        await router.answer(call, whole)
    return caught.value


# ---------------------------------------------------------------- choosing


@pytest.fixture
def catalog() -> Router:
    models = [
        model("gemini/small", context_tokens=50),
        model("groq/no-tools", supports_tools=False),
        model("groq/no-json", supports_json=False),
        model("nvidia/all"),
        model("mistral/no-key"),
    ]
    return make_router(
        FakeAdapter("gemini"), FakeAdapter("groq"), FakeAdapter("nvidia"), models=models
    )


PHOTO = "data:image/png;base64," + "iVBORw0KGgo+/=" * 100_000


def test_a_picture_goes_only_to_models_that_can_see_and_does_not_count_as_text():
    parts = [{"type": "text", "text": "What is this?"}, {"type": "image_url"}]
    parts[1]["image_url"] = {"url": PHOTO}
    models = [model("groq/blind"), model("gemini/sees", supports_images=True)]
    router = make_router(FakeAdapter("groq"), FakeAdapter("gemini"), models=models)
    messages = [{"role": "user", "content": parts}]
    assert names(router, messages=messages) == ["gemini/sees"]
    assert 1000 < prompt_tokens(make_call(messages=messages).req) < 1100


@pytest.mark.parametrize("name", ["auto", "gpt-4o", ""])
def test_auto_and_unknown_names_take_every_model_once_per_provider_first(catalog, name):
    # All cost the same here, so the names decide.
    everyone = ["gemini/small", "groq/no-json", "nvidia/all", "groq/no-tools"]
    assert names(catalog, model=name) == everyone


@pytest.mark.parametrize("name", ["groq/no-json", "no-json"])
def test_a_known_model_goes_first_and_the_others_stay_as_a_fallback(catalog, name):
    chosen = names(catalog, model=name)
    assert chosen[0] == "groq/no-json"
    assert set(chosen) == {"gemini/small", "groq/no-tools", "groq/no-json", "nvidia/all"}


def last_resort_router() -> Router:
    models = [
        model("groq/1"),
        model("groq/2"),
        model("local/1", last_resort=True),
        model("nvidia/1"),
    ]
    adapters = [FakeAdapter(name) for name in ("groq", "local", "nvidia")]
    return make_router(*adapters, models=models)


def test_a_last_resort_goes_after_everyones_second_model():
    assert names(last_resort_router()) == ["groq/1", "nvidia/1", "groq/2", "local/1"]


def test_a_last_resort_goes_first_when_the_caller_names_it():
    chosen = names(last_resort_router(), model="local/1")
    assert chosen == ["local/1", "groq/1", "nvidia/1", "groq/2"]


def test_the_failed_provider_is_not_a_candidate(catalog):
    assert names(catalog, chaos="fail-provider=groq") == ["gemini/small", "nvidia/all"]


def test_only_models_that_can_do_the_job(catalog):
    schema = {"type": "json_schema", "json_schema": {"schema": {}}}
    assert "groq/no-tools" not in names(catalog, tools=[TOOL])
    assert "groq/no-json" not in names(catalog, response_format=schema)
    assert "groq/no-json" in names(catalog, response_format={"type": "text"})
    assert "gemini/small" not in names(catalog, max_tokens=60)
    assert "gemini/small" not in names(catalog, messages=[{"role": "user", "content": "x" * 400}])


def test_a_request_that_fits_no_model_is_the_callers_problem(catalog):
    with pytest.raises(GatewayError) as caught:
        names(catalog, max_tokens=1_000_000)
    assert caught.value.status == 400


def test_no_models_at_all_is_our_problem():
    with pytest.raises(GatewayError) as caught:
        names(make_router(FakeAdapter("groq"), models=[model("nvidia/no-key")]))
    assert caught.value.status == 502


# ---------------------------------------------------------------- policies


def ranked(policy: str, models: list, seen: Seen | None = None, **fields) -> list[str]:
    call = make_call(**fields)
    call.caller = replace(call.caller, routing_policy=policy)
    return [m.id for m in in_order(call, models, seen or Seen())]


THREE = [
    model("groq/good", quality_score=0.9, inr_per_1m_out=Decimal(9_000_000)),
    model("gemini/mid", quality_score=0.7, inr_per_1m_out=Decimal(5_000_000)),
    model("nvidia/cheap", quality_score=0.2),
]


@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        ("cheapest", ["nvidia/cheap", "gemini/mid", "groq/good"]),
        ("best", ["groq/good", "gemini/mid", "nvidia/cheap"]),
        ("fastest", ["gemini/mid", "nvidia/cheap", "groq/good"]),
    ],
)
def test_each_policy_has_its_own_order(policy, expected):
    # Nobody has measured nvidia/cheap yet, so it stands between a fast and a slow model.
    seen = Seen(first_text_ms={"groq/good": 4000.0, "gemini/mid": 200.0})
    for models in itertools.permutations(THREE):
        assert ranked(policy, models, seen) == expected


def test_the_cheapest_depends_on_the_length_of_the_answer():
    models = [
        model("groq/dear-input", inr_per_1m_in=Decimal(50_000_000), inr_per_1m_out=Decimal(1)),
        model("nvidia/dear-output"),
    ]
    assert ranked("cheapest", models, max_tokens=5)[0] == "nvidia/dear-output"
    assert ranked("cheapest", models, max_tokens=50_000)[0] == "groq/dear-input"


@pytest.mark.parametrize("policy", ["cheapest", "fastest", "best"])
def test_ties_are_decided_by_price_and_then_by_name(policy):
    dear = model("groq/a", inr_per_1m_out=Decimal(3_000_000))
    models = [dear, model("nvidia/c"), model("gemini/b")]
    expected = ["gemini/b", "nvidia/c", "groq/a"]
    for order in itertools.permutations(models):
        assert ranked(policy, order) == expected


def test_what_goes_to_the_back_and_in_which_order():
    models = [model(name) for name in ("a/1", "b/1", "c/1", "d/1", "e/1", "f/1")]
    models.append(model("g/1", last_resort=True))
    seen = Seen(open={"a"}, paused={"b/1"}, low_quota={"c/1": 10, "d/1": 40})
    expected = ["e/1", "f/1", "d/1", "c/1", "a/1", "b/1", "g/1"]
    assert ranked("cheapest", models, seen) == expected
    # The caller's own choice stays in front, whatever we think of it.
    assert ranked("cheapest", models, seen, model="a/1")[0] == "a/1"
    assert ranked("cheapest", models, seen, model="c/1")[0] == "c/1"


def test_a_model_without_quota_is_no_candidate_even_when_it_is_named():
    models = [model("a/1"), model("b/1")]
    assert ranked("cheapest", models, Seen(no_quota_for_s={"a/1": 9}), model="a/1") == ["b/1"]


# ---------------------------------------------------------------- falling back


async def test_the_provider_gets_its_own_name_for_the_model():
    groq = FakeAdapter("groq", *WORKS)
    answer = await make_router(groq).answer(make_call(model="auto"), whole=True)
    assert groq.requests[0].model == "one"
    assert answer.response().model == "groq/one"  # and the caller sees who answered


@pytest.mark.parametrize("whole", [True, False])
@pytest.mark.parametrize("kind", [LIMITED, BROKEN, FailureKind.TIMEOUT, FailureKind.UNAVAILABLE])
async def test_the_next_provider_takes_over(kind, whole):
    call = make_call()
    router = make_router(FakeAdapter("groq", fail(kind, status=599)), FakeAdapter("nvidia", *WORKS))
    answer = await router.answer(call, whole)
    assert answer.model.id == "nvidia/one"
    tries = 2 if kind is BROKEN else 1  # only a 5xx is worth a second try
    assert outcomes(call) == [("groq", kind.value)] * tries + [("nvidia", "ok")]
    assert call.trace.attempts[0].status == 599
    assert call.trace.fallback is True


async def test_no_fallback_when_the_first_one_works():
    call = make_call()
    await make_router(FakeAdapter("groq", *WORKS), FakeAdapter("nvidia")).answer(call, whole=True)
    assert call.trace.fallback is False


async def test_a_plain_answer_that_breaks_half_way_starts_again_elsewhere():
    call = make_call()
    router = make_router(
        FakeAdapter("groq", say("half an ans"), fail(BROKEN)), FakeAdapter("nvidia", *WORKS)
    )
    answer = await router.answer(call, whole=True)
    assert answer.response().choices[0].message.content == "hello"
    assert outcomes(call) == [("groq", "retryable")] * 2 + [("nvidia", "ok")]


async def test_the_second_try_is_the_same_model_after_a_short_wait():
    call = make_call()
    groq = FailsFirst("groq", fail(BROKEN))
    started = time.perf_counter()
    answer = await make_router(groq, FakeAdapter("nvidia")).answer(call, whole=True)
    assert 0.09 < time.perf_counter() - started < 1
    assert answer.model.id == "groq/one"
    assert outcomes(call) == [("groq", "retryable"), ("groq", "ok")]
    assert call.trace.fallback is False  # the caller got the model that was chosen first


async def test_one_request_has_only_one_second_try():
    call = make_call()
    broken = [FakeAdapter(name, fail(BROKEN)) for name in ("gemini", "groq")]
    await make_router(*broken, FakeAdapter("nvidia", *WORKS)).answer(call, whole=True)
    assert [name for name, _ in outcomes(call)] == ["gemini", "gemini", "groq", "nvidia"]


async def test_the_callers_mistake_is_not_tried_elsewhere():
    nvidia = FakeAdapter("nvidia", *WORKS)
    router = make_router(FakeAdapter("groq", fail(FailureKind.CLIENT_ERROR)), nvidia)
    error = await failure(router, make_call())
    assert (error.status, error.code) == (400, "invalid_request")
    assert nvidia.requests == []


async def test_at_most_five_attempts():
    groq = FakeAdapter("groq", fail(BROKEN))
    router = make_router(groq, models=[model(f"groq/{number}") for number in range(9)])
    await failure(router, make_call())
    assert len(groq.requests) == 5


async def test_a_failing_provider_cannot_use_up_the_attempts():
    models = [model(f"groq/{number}") for number in range(9)] + [model("nvidia/one")]
    router = make_router(
        FakeAdapter("groq", fail(BROKEN)), FakeAdapter("nvidia", *WORKS), models=models
    )
    assert (await router.answer(make_call(), whole=True)).model.id == "nvidia/one"


async def test_a_429_concerns_one_model_and_not_its_provider():
    call = make_call()
    limited, works = [fail(LIMITED, status=429)], WORKS
    groq = FakeAdapter("groq", by_model={"1": limited, "2": limited, "3": works})
    router = make_router(groq, models=[model(f"groq/{number}") for number in (1, 2, 3)])
    assert (await router.answer(call, whole=True)).model.id == "groq/3"
    assert [attempt.outcome for attempt in call.trace.attempts] == ["rate_limited"] * 2 + ["ok"]


async def test_all_rate_limited_is_a_429_with_the_shortest_wait():
    router = make_router(
        FakeAdapter("groq", fail(LIMITED, retry_after_s=30)),
        FakeAdapter("nvidia", fail(LIMITED, retry_after_s=6.2)),
        FakeAdapter("openrouter", fail(LIMITED)),
    )
    error = await failure(router, make_call())
    assert (error.status, error.code) == (429, "rate_limit_exceeded")
    assert error.headers["retry-after"] == "7"


async def test_any_other_total_failure_is_a_502():
    router = make_router(
        FakeAdapter("groq", fail(LIMITED)), FakeAdapter("nvidia", fail(FailureKind.TIMEOUT))
    )
    error = await failure(router, make_call())
    assert (error.status, error.code) == (502, "provider_unavailable")


# ---------------------------------------------------------------- empty answers


ONLY_A_ROLE = ChatChunk(id="c", model="m", choices=[ChunkChoice(delta=Delta(role="assistant"))])


async def pass_on(answer) -> list[ChatChunk]:
    return [chunk async for chunk in answer]


@pytest.mark.parametrize("whole", [True, False])
@pytest.mark.parametrize("nothing", [EMPTY, [ONLY_A_ROLE, *EMPTY], [count(80, 10)], [say("")]])
async def test_an_empty_answer_is_a_failed_attempt(nothing, whole):
    call = make_call()
    router = make_router(FakeAdapter("groq", *nothing), FakeAdapter("nvidia", *WORKS))
    answer = await router.answer(call, whole)
    assert answer.model.id == "nvidia/one"
    # "unavailable" does not count for the breaker: the caller's small limit is to blame.
    assert outcomes(call) == [("groq", "unavailable"), ("nvidia", "ok")]
    assert call.trace.attempts[0].status == 200
    assert call.trace.fallback is True


async def test_the_tokens_of_an_empty_answer_are_not_lost():
    call = make_call()
    router = make_router(FakeAdapter("groq", *EMPTY), FakeAdapter("nvidia", *WORKS))
    answer = await router.answer(call, whole=True)
    assert answer.usage().total_tokens == 15  # the caller sees only the answer they got
    spent = [(attempt.tokens_in, attempt.tokens_out) for attempt in call.trace.attempts]
    assert spent == [(80, 10), (10, 5)]


@pytest.mark.parametrize("whole", [True, False])
async def test_when_every_answer_is_empty_the_caller_gets_the_last_one(whole):
    call = make_call()
    last = [ONLY_A_ROLE, say("", "length"), count(70, 9)]
    router = make_router(FakeAdapter("groq", *EMPTY), FakeAdapter("nvidia", *last))
    answer = await router.answer(call, whole)
    finishes = [chunk.choices[0].finish_reason for chunk in await pass_on(answer)]
    assert finishes == [None, "length"]
    response = answer.response()
    assert response.model == "nvidia/one"
    assert response.choices[0].message.content == ""
    assert response.usage.total_tokens == 79
    assert call.trace.fallback is True


async def test_an_empty_answer_is_better_than_an_error():
    call = make_call()
    router = make_router(FakeAdapter("groq", *EMPTY), FakeAdapter("nvidia", fail(BROKEN)))
    assert (await router.answer(call, whole=True)).model.id == "groq/one"
    assert outcomes(call) == [("groq", "unavailable")] + [("nvidia", "retryable")] * 2
    assert call.trace.fallback is False


async def test_empty_answers_use_up_attempts_too():
    groq = FakeAdapter("groq", *EMPTY)
    router = make_router(groq, models=[model(f"groq/{number}") for number in range(9)])
    await router.answer(make_call(), whole=True)
    assert len(groq.requests) == 5


async def test_a_stream_is_not_committed_before_the_first_text():
    call = make_call()
    groq = FakeAdapter("groq", ONLY_A_ROLE, fail(BROKEN))
    answer = await make_router(groq, FakeAdapter("nvidia", *WORKS)).answer(call, whole=False)
    assert answer.model.id == "nvidia/one"


async def test_what_came_before_the_first_text_is_passed_on():
    router = make_router(FakeAdapter("groq", ONLY_A_ROLE, *WORKS))
    chunks = await pass_on(await router.answer(make_call(), whole=False))
    assert [chunk.choices[0].delta.content for chunk in chunks] == [None, "hel", "lo"]


async def test_a_tool_call_without_text_is_an_answer():
    router = make_router(FakeAdapter("groq", call_tool("{}")), FakeAdapter("nvidia", *WORKS))
    answer = await router.answer(make_call(tools=[TOOL]), whole=False)
    assert answer.model.id == "groq/one"


# ---------------------------------------------------------------- time limits


@pytest.mark.parametrize("whole", [True, False])
async def test_a_provider_that_never_answers_is_given_up_after_its_own_limit(whole):
    call = make_call()
    models = [model("groq/one", first_byte_timeout_s=0.05), model("nvidia/one")]
    router = make_router(FakeAdapter("groq", 30), FakeAdapter("nvidia", *WORKS), models=models)
    answer = await router.answer(call, whole)
    assert answer.model.id == "nvidia/one"
    assert outcomes(call)[0] == ("groq", "timeout")
    assert 40 < call.trace.attempts[0].latency_ms < 1000


async def test_a_role_does_not_stop_the_clock():
    models = [model("groq/one", first_byte_timeout_s=0.05), model("nvidia/one")]
    groq = FakeAdapter("groq", ONLY_A_ROLE, 30)
    router = make_router(groq, FakeAdapter("nvidia", *WORKS), models=models)
    assert (await router.answer(make_call(), whole=False)).model.id == "nvidia/one"


async def test_the_limit_is_for_each_wait_not_for_the_whole_answer():
    models = [model("groq/one", first_byte_timeout_s=0.3)]
    steady = FakeAdapter("groq", say("a"), 0.15, say("b"), 0.15, say("c"), 0.15, *WORKS)
    answer = await make_router(steady, models=models).answer(make_call(), whole=True)
    assert answer.response().choices[0].message.content == "abchello"


async def test_a_provider_that_falls_silent_half_way_is_replaced():
    call = make_call()
    models = [model("groq/one", first_byte_timeout_s=0.05), model("nvidia/one")]
    router = make_router(
        FakeAdapter("groq", say("a"), 30), FakeAdapter("nvidia", *WORKS), models=models
    )
    answer = await router.answer(call, whole=True)
    assert answer.response().choices[0].message.content == "hello"
    assert outcomes(call) == [("groq", "timeout"), ("nvidia", "ok")]


async def test_the_last_resort_gets_the_last_attempt():
    remote = [model(f"{name}/{number}") for name in ("groq", "nvidia") for number in range(3)]
    local = model("local/one", last_resort=True)
    broken = [FakeAdapter(name, fail(BROKEN)) for name in ("groq", "nvidia")]
    router = make_router(*broken, FakeAdapter("local", *WORKS), models=[*remote, local])
    call = make_call()
    assert (await router.answer(call, whole=True)).model is local
    assert len(call.trace.attempts) == gateway.router.MAX_ATTEMPTS


async def test_the_whole_request_has_a_limit_too(monkeypatch):
    monkeypatch.setattr(gateway.router, "TOTAL_TIMEOUT_S", 0.2)
    monkeypatch.setattr(gateway.router, "MIN_ATTEMPT_S", 0.1)
    call = make_call()
    router = make_router(FakeAdapter("groq", say("a"), 30), FakeAdapter("nvidia", 30))
    assert (await failure(router, call)).status == 502
    # Nobody asks nvidia any more, so the trace does not blame it either.
    assert outcomes(call) == [("groq", "timeout")]
    assert sum(attempt.latency_ms for attempt in call.trace.attempts) < 1000


async def test_the_last_candidate_gets_all_the_time_that_is_left():
    models = [model("groq/one", first_byte_timeout_s=0.05)]
    models.append(model("nvidia/one", first_byte_timeout_s=0.05))
    slow = FakeAdapter("nvidia", 0.3, *WORKS)
    call = make_call()
    answer = await make_router(FakeAdapter("groq", 30), slow, models=models).answer(call, False)
    assert answer.model.id == "nvidia/one"
    assert outcomes(call) == [("groq", "timeout"), ("nvidia", "ok")]
    assert answer.first_text_ms > 250


@pytest.mark.parametrize("others", ["no quota", LIMITED, BROKEN])
@pytest.mark.parametrize("works", [True, False])
async def test_a_model_given_up_early_is_asked_again_when_nobody_else_can(works, others):
    """Seen with 50 customers at once: the others' quota was gone when their turn came."""
    models = [model("groq/one", first_byte_timeout_s=0.05), model("nvidia/one")]
    slow = FakeAdapter("groq", 0.3, *(WORKS if works else [fail(FailureKind.UNAVAILABLE)]))
    other = FakeAdapter("nvidia", fail(BROKEN if others == "no quota" else others))
    router = make_router(slow, other, models=models)
    if others == "no quota":

        async def count_request(one):
            return 30 if one.provider == "nvidia" else None

        router._memory.count_request = count_request
    call = make_call()
    if works:
        assert (await router.answer(call, whole=False)).model.id == "groq/one"
    else:
        assert (await failure(router, call)).status == 502
    asked = [outcome for provider, outcome in outcomes(call) if provider == "groq"]
    assert asked == ["timeout", "ok" if works else "unavailable"]  # once more, and not for ever


async def test_the_last_attempt_is_patient_even_when_models_are_left(monkeypatch):
    monkeypatch.setattr(gateway.router, "MAX_ATTEMPTS", 1)
    models = [model(f"groq/{number}", first_byte_timeout_s=0.05) for number in range(3)]
    router = make_router(FakeAdapter("groq", 0.2, *WORKS), models=models)
    assert (await router.answer(make_call(), whole=True)).model.id == "groq/0"


@pytest.mark.parametrize(
    ("steps", "its_fault"),
    [
        ([say("a"), 0.1, say("b"), 0.1, say("c"), 0.1, say("d"), 30], False),
        ([say("a"), 30], True),
    ],
)
async def test_a_long_answer_is_not_the_providers_fault_but_silence_is(steps, its_fault):
    """R27: a caller who asks for more than fits into our 60 s must not open a breaker."""
    one = model("groq/one", first_byte_timeout_s=0.25)
    adapter = FakeAdapter("groq", *steps)
    req = make_call().req
    deadline = anyio.current_time() + 0.4
    answer = ProviderAnswer(adapter.stream(req), one, req, deadline, patient=True)
    await answer.begin()
    with pytest.raises(ProviderError) as caught:
        await answer.read_to_end()
    assert caught.value.kind is FailureKind.TIMEOUT
    assert answer.provider_failed is its_fault


# ---------------------------------------------------------------- chaos


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("fail-provider=groq", {"groq"}),
        ("Fail-Provider = GROQ ", {"groq"}),
        ("fail-provider=groq,nvidia", {"groq", "nvidia"}),
        ("fail-provider=groq, nvidia ,", {"groq", "nvidia"}),
        ("fail-provider=groq; fail-provider=nvidia", {"groq", "nvidia"}),
        ('fail-provider="groq"', {"groq"}),
        ("fail-provider=", set()),
        ("fail-provider=unknown", set()),
        ("slow-provider=groq", set()),
        ("", set()),
    ],
)
def test_the_chaos_header_is_read_leniently(header, expected):
    known = {"groq", "gemini", "nvidia", "openrouter"}
    assert chaos_providers(Headers({"x-tomato-chaos": header})) & known == expected


def test_the_chaos_header_may_be_repeated():
    raw = [(b"x-tomato-chaos", b"fail-provider=groq"), (b"x-tomato-chaos", b"fail-provider=nvidia")]
    assert chaos_providers(Headers(raw=raw)) >= {"groq", "nvidia"}


@pytest.mark.parametrize("victim", ["groq", "nvidia"])
async def test_the_request_succeeds_without_the_failed_provider(victim):
    adapters = {name: FakeAdapter(name, *WORKS) for name in ("groq", "nvidia")}
    call = make_call(chaos=f"fail-provider={victim}")
    answer = await make_router(*adapters.values()).answer(call, whole=True)
    assert answer.model.provider != victim
    assert adapters[victim].requests == []


async def test_chaos_shows_in_the_trace_once_per_provider_and_costs_no_attempt():
    models = [model(f"groq/{number}") for number in range(9)] + [model("nvidia/one")]
    router = make_router(FakeAdapter("groq"), FakeAdapter("nvidia", *WORKS), models=models)
    call = make_call(chaos="fail-provider=groq")
    await router.answer(call, whole=True)
    assert outcomes(call) == [("groq", "chaos"), ("nvidia", "ok")]
    assert call.trace.fallback is True


async def test_chaos_for_the_only_provider_is_a_502():
    router = make_router(FakeAdapter("groq", *WORKS))
    assert (await failure(router, make_call(chaos="fail-provider=groq"))).status == 502


# ---------------------------------------------------------------- usage


async def test_the_providers_own_count_wins():
    answer = await make_router(FakeAdapter("groq", *WORKS)).answer(make_call(), whole=True)
    assert answer.usage().total_tokens == 15
    assert answer.usage_estimated is False


async def test_without_a_count_we_estimate_and_say_so():
    groq = FakeAdapter("groq", say("x" * 40, "stop"))
    answer = await make_router(groq).answer(make_call(), whole=True)
    usage = answer.usage()
    assert usage.completion_tokens == 10
    assert usage.prompt_tokens > 0
    assert usage.total_tokens == usage.prompt_tokens + 10
    assert answer.usage_estimated is True


# ---------------------------------------------------------------- what the budget allows


def test_the_worst_case_is_the_longest_answer_the_caller_allows():
    one = model("groq/one")  # ₹1 for a token in, ₹2 for a token out
    call = make_call(max_tokens=100, n=2)
    tokens_in = int(call.prompt_tokens * 2.5) + 250
    assert call.worst_cost_inr(one) == tokens_in + 2 * 2 * 100
    assert make_call().worst_cost_inr(one) == tokens_in + 2 * 2048


def test_models_that_the_budget_cannot_pay_for_are_left_out():
    dear = model("groq/dear", inr_per_1m_out=Decimal(9_000_000))
    router = make_router(FakeAdapter("groq"), models=[dear, model("groq/cheap")])
    call = make_call(max_tokens=100)
    assert {m.id for m in router.able(call)} == {"groq/dear", "groq/cheap"}
    call.max_cost_inr = call.worst_cost_inr(dear) - 1
    assert [m.id for m in in_order(call, router.able(call), Seen())] == ["groq/cheap"]


# ---------------------------------------------------------------- routes


def route_call(header: str | None = None, model: str = "auto", **own: Route) -> Call:
    call = make_call(model=model)
    call.caller = replace(call.caller, routes=BUILT_IN_ROUTES | own)
    call.headers = Headers({"X-Tomato-Route": header} if header else {})
    return call


def order(call: Call) -> list[str]:
    router = make_router(
        *(FakeAdapter(name) for name in ("groq", "gemini", "nvidia")), models=THREE
    )
    return [m.id for m in in_order(call, router.able(call), Seen())]


BY_PRICE, BY_QUALITY = (
    ["nvidia/cheap", "gemini/mid", "groq/good"],
    ["groq/good", "gemini/mid", "nvidia/cheap"],
)


def test_a_route_brings_its_own_policy_and_models():
    refunds = Route("best", ["nvidia/cheap", "gemini/mid", "someone/gone"])
    for call in (
        route_call("refunds", refunds=refunds),
        route_call(None, "refunds", refunds=refunds),
    ):
        assert order(call) == ["gemini/mid", "nvidia/cheap"]
        assert call.trace.route == "refunds"


def test_every_team_can_name_a_policy():
    assert order(route_call(None, "best")) == order(route_call("best")) == BY_QUALITY
    assert order(route_call("cheapest", "best")) == BY_PRICE, "the header wins"
    assert order(route_call("best", best=Route("cheapest", []))) == BY_PRICE, "the team's own wins"


def test_without_a_route_the_policy_of_the_team_counts():
    call = route_call(None, "gpt-whatever")
    assert order(call) == BY_PRICE and call.trace.route is None
    assert order(route_call("best", "gemini/mid"))[0] == "gemini/mid", "a named model stays first"


def test_a_model_outside_of_the_route_does_not_answer():
    call = route_call("small", "groq/good", small=Route("best", ["nvidia/cheap"]))
    assert order(call) == ["nvidia/cheap"]


@pytest.mark.parametrize(
    ("call", "status"),
    [
        (route_call("no-such-route"), 400),
        (route_call("old", old=Route("best", ["someone/gone"])), 502),
    ],
)
def test_a_route_that_cannot_work_says_so(call, status):
    with pytest.raises(GatewayError) as caught:
        order(call)
    assert caught.value.status == status and "route" in caught.value.message
