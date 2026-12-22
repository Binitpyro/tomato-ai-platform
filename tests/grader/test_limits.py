"""Requests per minute and budgets, as set through the hook."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from common.config import Settings
from common.pricing import ModelInfo, cost_inr, read_catalog
from tests.grader.client import PROVIDERS, Mock, error_of

pytestmark = pytest.mark.stack

rate_limits = pytest.mark.xfail(strict=True, raises=AssertionError, reason="Wave 2: rate limits")
budgets = pytest.mark.xfail(strict=True, raises=AssertionError, reason="Wave 2: budgets")

OK = (200, None)
TOO_MANY = (429, "rate_limit_exceeded")
NO_MONEY = (429, "budget_exceeded")
LONG = 2000  # output tokens; long answers make the price of the prompt unimportant


# ---------------------------------------------------------------- requests per minute


@rate_limits
@pytest.mark.parametrize("rpm", [2, "2"])
def test_two_per_minute_means_two(gateway, rpm):
    team = gateway.new_team(rpm=rpm)
    responses = [team.post() for _ in range(3)]
    assert [error_of(response) for response in responses] == [OK, OK, TOO_MANY]
    refused = responses[-1]
    assert refused.json()["error"]["type"] == "rate_limit_exceeded"
    assert "2" in refused.json()["error"]["message"], "the message should name the limit"
    assert 1 <= int(refused.headers["retry-after"]) <= 60
    assert refused.headers["x-should-retry"] == "false"
    assert error_of(team.post(stream=True)) == TOO_MANY
    assert error_of(gateway.new_team(rpm=rpm).post()) == OK, "another team has its own limit"


@rate_limits
def test_parallel_requests_cannot_slip_past_the_limit(gateway):
    team = gateway.new_team(rpm=3)
    with ThreadPoolExecutor(10) as pool:
        outcomes = Counter(error_of(r) for r in pool.map(lambda _: team.post(), range(10)))
    assert outcomes == {OK: 3, TOO_MANY: 7}


# ---------------------------------------------------------------- budgets


def catalog() -> list[ModelInfo]:
    settings = Settings.from_env()
    return read_catalog(settings.model_catalog_path, settings.fx_inr_per_usd)


def spent(mock: Mock) -> Decimal:
    """What the providers really charge: their own token counts at our list prices."""
    prices = {(model.provider, model.provider_model): model for model in catalog()}
    total = Decimal(0)
    for request in mock.requests():
        usage = mock.reported_usage(request)
        model = prices[request["provider"], request["body"]["model"]]
        total += cost_inr(model, usage["prompt_tokens"], usage["completion_tokens"])
    return total


def tight_budget() -> tuple[ModelInfo, Decimal]:
    """The dearest model, and money for two and a half long answers from it. The tests ask for it
    by name: `auto` may pick a cheaper one, and the money would last longer."""
    models = [model for model in catalog() if model.provider in PROVIDERS]
    model = max(models, key=lambda model: model.inr_per_1m_out)
    return model, cost_inr(model, 100, LONG) * Decimal("2.5")


@budgets
@pytest.mark.parametrize("budget", [0, "0", 0.000001])
def test_no_money_blocks_at_once(gateway, mock, budget):
    team = gateway.new_team(budget_inr=budget)
    for stream in (False, True):
        response = team.post(stream=stream)
        assert error_of(response) == NO_MONEY
        assert response.json()["error"]["type"] == "insufficient_quota"
        assert response.headers["x-should-retry"] == "false"
    assert mock.called() == []


@budgets
def test_ten_requests_at_once_never_overspend(gateway, mock):
    model, budget = tight_budget()
    provider = model.provider
    headers = gateway.only(provider)
    team = gateway.new_team(budget_inr=float(budget))
    mock.set(provider, tokens=LONG, delay_s=0.5)  # slow, so that all ten overlap

    def ask(_: int) -> tuple[int, str | None]:
        return error_of(team.post(headers=headers, model=model.id, max_tokens=LONG))

    with ThreadPoolExecutor(10) as pool:
        outcomes = Counter(pool.map(ask, range(10)))
    assert outcomes.keys() == {OK, NO_MONEY}, outcomes
    mock.set(provider, tokens=LONG)
    assert spent(mock) <= budget


@budgets
def test_only_the_real_cost_is_charged(gateway, mock):
    """Each request reserves the price of a long answer. Short answers must give the rest back."""
    model, budget = tight_budget()
    provider = model.provider
    headers = gateway.only(provider)
    team = gateway.new_team(budget_inr=float(budget))
    short = [
        error_of(team.post(headers=headers, model=model.id, max_tokens=LONG)) for _ in range(8)
    ]
    assert short == [OK] * 8
    mock.reset()
    mock.set(provider, tokens=LONG)
    long = [
        error_of(team.post(headers=headers, model=model.id, max_tokens=LONG)) for _ in range(12)
    ]
    assert long[0] == OK and long[-1] == NO_MONEY, long
    assert spent(mock) <= budget
