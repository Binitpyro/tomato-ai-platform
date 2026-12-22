"""What a caller reads about the limit. The counting is tested with a real Redis, in
tests/integration/test_redis_limits.py."""

import pytest
from test_gateway_fakes import redis_away

from common.errors import GatewayError
from gateway.limits import count_request


class Redis:
    """Always gives the same answer: accepted, left, ms until all are back, ms until the next."""

    def __init__(self, *answer: int) -> None:
        self.answer = answer

    async def eval(self, *_):
        return self.answer


async def test_an_accepted_request_says_what_is_left():
    headers = await count_request(Redis(1, 4, 60_000, 0), "rl:7", 5, "")
    assert headers == {
        "x-ratelimit-limit-requests": "5",
        "x-ratelimit-remaining-requests": "4",
        "x-ratelimit-reset-requests": "60s",
    }


@pytest.mark.parametrize(
    ("wait_ms", "seconds"), [(1, "1"), (1000, "1"), (1001, "2"), (60_000, "60")]
)
async def test_a_refused_request_says_how_long_to_wait(wait_ms, seconds):
    with pytest.raises(GatewayError) as caught:
        await count_request(Redis(0, 0, 59_500, wait_ms), "rl:7", 5, "this key allows 5 a minute")
    error = caught.value
    assert (error.status, error.code) == (429, "rate_limit_exceeded")
    assert "this key allows 5 a minute" in error.message and f"{seconds} seconds" in error.message
    assert error.headers["retry-after"] == seconds
    assert error.headers["x-ratelimit-remaining-requests"] == "0"
    assert error.headers["x-ratelimit-reset-requests"] == "59.5s"


async def test_without_redis_there_is_no_limit():
    assert await count_request(redis_away(), "rl:7", 0, "") == {}
