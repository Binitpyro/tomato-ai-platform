"""Fixtures for tests/contract and tests/grader, which drive a running stack from outside.

Run these two suites one after the other, never in parallel. The mock has one behaviour and one
list of requests for the whole stack, so a second run would reset them under the first one's feet.
"""

from collections.abc import Iterator

import httpx
import pytest

from tests.grader.client import BASE_URL, MOCK_URL, Gateway, Mock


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


@pytest.fixture
def gateway(http: httpx.Client) -> Iterator[Gateway]:
    gateway = Gateway(http)
    if MOCK_URL:
        gateway.mock.reset()
    yield gateway
    if MOCK_URL:
        gateway.mock.reset()


@pytest.fixture
def mock(gateway: Gateway) -> Mock:
    if not MOCK_URL:
        pytest.fail("This test steers the mock providers, and TOMATO_MOCK_URL is empty.")
    return gateway.mock
