import logging

import httpx
import pytest
from fastapi import FastAPI

from common.errors import CODES, GatewayError, install_error_handlers
from common.schemas import ChatRequest

PHONE = "9876543210"


@pytest.fixture
async def client():
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/fail/{code}")
    async def fail(code: str):
        raise GatewayError(code, f"about {code}", {"retry-after": "12"})

    @app.get("/crash")
    async def crash():
        raise RuntimeError(f"secret prompt {PHONE}")

    @app.post("/chat")
    async def chat(_: ChatRequest):
        return {}

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


@pytest.mark.parametrize("code", CODES)
async def test_every_code_has_openai_shape(client, code):
    response = await client.get(f"/fail/{code}")
    status, kind = CODES[code]
    assert response.status_code == status
    assert response.json() == {"error": {"message": f"about {code}", "type": kind, "code": code}}
    assert response.headers["retry-after"] == "12"


async def test_only_our_429s_tell_the_sdk_not_to_retry(client):
    assert (await client.get("/fail/budget_exceeded")).headers["x-should-retry"] == "false"
    assert "x-should-retry" not in (await client.get("/fail/provider_unavailable")).headers


async def test_bad_body_names_the_field_but_never_the_value(client):
    body = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": "call 9876543210"}
    response = await client.post("/chat", json=body)
    assert response.status_code == 400
    assert "max_tokens" in response.json()["error"]["message"]
    assert "9876543210" not in response.text


async def test_unknown_url_wrong_method_and_crash(client):
    missing = await client.get("/nope")
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "not_found")
    assert (await client.get("/chat")).status_code == 405
    crash = await client.get("/crash")
    assert (crash.status_code, crash.json()["error"]["code"]) == (500, "internal_error")
    assert "9876543210" not in crash.text


async def test_the_log_of_a_crash_shows_where_but_never_the_message(client, caplog):
    await client.get("/crash")
    # What uvicorn does next, with the exception that Starlette raises again.
    try:
        raise RuntimeError(f"secret prompt {PHONE}")
    except RuntimeError as exc:
        logging.getLogger("uvicorn.error").error("Exception in ASGI application\n", exc_info=exc)
    assert "unhandled RuntimeError on /crash" in caplog.text
    assert "in crash" in caplog.text  # the function that failed
    assert PHONE not in caplog.text


def test_error_as_stream_event():
    line = GatewayError("provider_unavailable", "all providers failed").sse()
    assert line.startswith('data: {"error": {') and line.endswith("\n\n")
