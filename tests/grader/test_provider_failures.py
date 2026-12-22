"""What the caller sees when providers really fail. The mock makes them fail."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial

import pytest

from tests.grader.client import KINDS, Gateway, Mock, Team, chaos, error_of

pytestmark = pytest.mark.stack

breaker = pytest.mark.xfail(strict=True, raises=AssertionError, reason="Wave 2: breaker")


def first_choice(team: Team, mock: Mock) -> str:
    """The provider the router asks first at this moment."""
    mock.reset()
    team.ask()
    name = mock.called()[0]
    mock.reset()
    return name


def each_provider(gateway: Gateway, team: Team) -> dict[str, str]:
    """Every provider with one of its models. Asking for that model makes the router try the
    provider first; with `auto`, only the favourite would ever be tested."""
    models = {model.owned_by: model.id for model in team.sdk.models.list()}
    return {name: models[name] for name in gateway.providers()}


# ---------------------------------------------------------------- by header


@pytest.mark.parametrize(
    "header",
    [
        "fail-provider={0}",
        "fail-provider = {0}",
        "Fail-Provider={1}",
        "fail-provider={0},no-such-provider",
    ],
)
def test_the_named_provider_gets_no_request(gateway, mock, header):
    team = gateway.new_team()
    name = first_choice(team, mock)
    team.ask(headers={"X-Tomato-Chaos": header.format(name, name.upper())})
    assert mock.called() and name not in mock.called()


@breaker
def test_chaos_opens_only_the_callers_own_breaker(gateway, mock):
    team, other = gateway.new_team(), gateway.new_team()
    name = first_choice(team, mock)
    for _ in range(6):
        team.ask(headers=chaos(name))
    mock.reset()
    team.ask()
    assert name not in mock.called()
    mock.reset()
    other.ask()
    assert mock.called() == [name]


# ---------------------------------------------------------------- for real


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("fault", ["429", "500", "401"])
def test_requests_succeed_while_each_provider_is_broken(gateway, mock, fault, kind):
    team = gateway.new_team()
    problems = []
    for name, model in each_provider(gateway, team).items():
        mock.set(name, fault=fault, retry_after=1)
        problems += [f"{name}: {p}" for _ in range(3) if (p := team.problem(kind, model=model))]
        mock.set(name)
        assert name in mock.called()
    assert problems == []


def test_requests_succeed_while_each_provider_never_answers(gateway, mock):
    team = gateway.new_team()
    for name, model in each_provider(gateway, team).items():
        mock.set(name, fault="timeout")
        with ThreadPoolExecutor(len(KINDS)) as pool:  # together, as each may wait 10 s or more
            problems = list(pool.map(partial(team.problem, model=model), KINDS))
        mock.set(name)
        assert problems == [None] * len(KINDS), name
        assert name in mock.called()


@pytest.mark.parametrize("kind", ["plain", "tools"])
def test_a_whole_answer_that_breaks_off_is_fetched_elsewhere(gateway, mock, kind):
    team = gateway.new_team()
    problems = []
    for name, model in each_provider(gateway, team).items():
        mock.set(name, fault="cut_stream")
        problems += [f"{name}: {p}" for _ in range(3) if (p := team.problem(kind, model=model))]
        mock.set(name)
        assert name in mock.called()
    assert problems == []


@pytest.mark.parametrize("kind", ["plain", "stream"])
def test_an_empty_answer_is_fetched_elsewhere(gateway, mock, kind):
    """A model that reasons can use up a small max_tokens: status 200, but not one word."""
    team = gateway.new_team()
    problems = []
    for name, model in each_provider(gateway, team).items():
        mock.set(name, reply="")
        problems += [f"{name}: {p}" for _ in range(3) if (p := team.problem(kind, model=model))]
        mock.set(name)
        assert name in mock.called()
    assert problems == []


def test_a_stream_that_breaks_off_ends_with_an_error(gateway, mock):
    """Text that was already sent cannot be taken back, so no other provider can take over. The
    caller must learn that the answer is incomplete."""
    for name in gateway.providers():
        mock.set(name, fault="cut_stream")
    response = gateway.new_team().post(stream=True)
    if response.status_code != 200:  # nothing was sent yet: just as good
        assert error_of(response) == (502, "provider_unavailable")
        return
    events = [json.loads(x[6:]) for x in response.text.splitlines() if x.startswith("data: {")]
    assert events[-1].get("error", {}).get("code") == "provider_unavailable", events[-1]
    choices = [choice for event in events for choice in event.get("choices", [])]
    assert not any(choice["finish_reason"] for choice in choices)


@pytest.mark.parametrize("fault", ["429", "500"])
def test_one_healthy_provider_is_enough(gateway, mock, fault):
    team = gateway.new_team()
    names = gateway.providers()
    for healthy in names:
        for name in names:
            mock.set(name, **({} if name == healthy else {"fault": fault, "retry_after": 1}))
        problems = [team.problem(), team.problem("stream")]
        assert problems == [None, None], f"only {healthy} works"
        assert mock.called()[-1] == healthy


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fault", ["429", "500", "401"])
def test_when_everything_is_down_the_error_is_clear(gateway, mock, fault, stream):
    names = gateway.providers()
    for name in names:
        mock.set(name, fault=fault, retry_after=1)
    status, _ = error_of(gateway.new_team().post(stream=stream))
    assert status in (429, 502)
    called = mock.called()
    assert set(called) == set(names), "a provider was never tried"
    assert len(called) <= 5, "DECISIONS.md allows five attempts"


# ---------------------------------------------------------------- the breaker


@breaker
def test_the_breaker_opens_and_closes_again(gateway, mock):
    team = gateway.new_team(rpm=1000)
    name = first_choice(team, mock)
    mock.set(name, fault="500")
    for _ in range(6):
        team.ask()
    before = mock.called().count(name)
    for _ in range(3):
        team.ask()
    assert mock.called().count(name) == before, "the broken provider is still asked first"

    mock.reset()
    deadline = time.monotonic() + 120  # the first pause is 30 s, and 60 s after a failed probe
    while name not in mock.called():
        assert time.monotonic() < deadline, "the healthy provider never came back"
        time.sleep(1)
        team.ask()
