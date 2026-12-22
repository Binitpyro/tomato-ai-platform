"""Fixtures, mostly for tests/contract and tests/grader, which drive a running stack from outside.

Run these two suites one after the other, never in parallel. The mock has one behaviour and one
list of requests for the whole stack, so a second run would reset them under the first one's feet.
"""

import os
from collections.abc import Iterator
from urllib.parse import urlsplit

import httpx
import pytest
from redis import Redis
from redis.exceptions import RedisError

import common.db
from tests.grader.client import BASE_URL, MOCK_URL, Gateway, Mock


@pytest.fixture(autouse=True)
def ask_redis_again(monkeypatch) -> None:
    """A test without Redis must not make the next test go without it."""
    monkeypatch.setattr(common.db, "redis_back_at", 0.0)


@pytest.fixture(scope="session")
def http() -> Iterator[httpx.Client]:
    """One client for all tests: creating one loads every certificate and takes a second."""
    with httpx.Client(timeout=90) as client:
        for name, url in (("stack", BASE_URL), ("mock", MOCK_URL)):
            reason = None
            try:
                if url:
                    client.get(f"{url}/healthz")
            except httpx.TransportError as error:
                reason = type(error).__name__
            if reason:
                # Fail, never skip: a skipped test looks like a passing one.
                pytest.fail(
                    f"No {name} at {url} ({reason}). Start it with `docker compose -f "
                    "docker-compose.yml -f docker-compose.mock.yml up --build`, or set "
                    "TOMATO_BASE_URL and TOMATO_MOCK_URL.",
                    pytrace=False,
                )
        yield client


def forget_providers() -> None:
    """Delete what the router remembers about providers, or the breaker that one test opened would
    change the next. Database 0 is the one that a running stack uses."""
    url = os.environ.get("TEST_REDIS_URL") or "redis://localhost:6379/0"
    url = urlsplit(url)._replace(path="/0").geturl()
    try:
        with Redis.from_url(url) as redis:
            for pattern in ("cb:*", "cool:*", "lat:*", "quota:*"):
                for key in redis.scan_iter(pattern, count=1000):
                    redis.delete(key)
    except (OSError, RedisError) as error:
        address = f"{urlsplit(url).hostname}:{urlsplit(url).port}"
        pytest.fail(
            f"No Redis at {address} ({type(error).__name__}). Set TEST_REDIS_URL to the one that"
            " the stack uses.",
            pytrace=False,
        )


@pytest.fixture
def gateway(http: httpx.Client) -> Iterator[Gateway]:
    gateway = Gateway(http)
    if MOCK_URL:
        gateway.mock.reset()
        forget_providers()
    yield gateway
    if MOCK_URL:
        gateway.mock.reset()
        forget_providers()


@pytest.fixture
def mock(gateway: Gateway) -> Mock:
    if not MOCK_URL:
        pytest.fail("This test steers the mock providers, and TOMATO_MOCK_URL is empty.")
    return gateway.mock
