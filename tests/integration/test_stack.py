"""Checks the running stack from outside, through Caddy, the way a caller sees it.

Start it first with `docker compose up --build`. If it is not running these tests fail rather than
skip, so a broken deployment can never look like a pass.
"""

import os

import httpx
import pytest

pytestmark = pytest.mark.stack

BASE_URL = os.environ.get("TOMATO_BASE_URL", "http://localhost").rstrip("/")


def get(path: str) -> httpx.Response:
    try:
        return httpx.get(BASE_URL + path, timeout=10)
    except httpx.TransportError as exc:
        reason = type(exc).__name__
    # Outside the except block, so the message is not buried under httpx's own traceback.
    pytest.fail(
        f"No stack at {BASE_URL} ({reason}). Start it with `docker compose up --build`, "
        "or point TOMATO_BASE_URL at a running one.",
        pytrace=False,
    )


# trace_worker and eval_runner are missing on purpose: Caddy has no route to them.
@pytest.mark.parametrize(
    ("path", "service"),
    [
        ("/healthz", "gateway"),
        ("/control/healthz", "control"),
        ("/agent/healthz", "refund_agent"),
        ("/mcp/healthz", "mcp_server"),
    ],
)
def test_service_answers_as_itself(path: str, service: str) -> None:
    response = get(path)
    assert response.status_code == 200, response.text
    assert response.json() == {"service": service, "status": "ok"}


def test_agent_without_slash_redirects() -> None:
    response = get("/agent")
    assert response.is_redirect
    assert response.headers["location"] == "/agent/"


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/api/eval/team"])
def test_a_body_that_is_too_large_never_reaches_python(path: str) -> None:
    """Reading it would stop every stream of a gateway worker for seconds."""
    body = '{"messages": [' + '{"type": ""},' * 250_000 + "{}]}"  # 3 MB
    response = httpx.post(BASE_URL + path, content=body, timeout=10)
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "invalid_request"
