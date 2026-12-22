"""What only the real providers can answer. About ten requests, and only when asked for:

    uv run --env-file .env pytest tests/contract/test_live.py -m live

Needs the keys of Groq, Gemini and Cloudflare in .env, and no running stack.
"""

import asyncio
import base64
import json
import struct
import zlib
from collections.abc import AsyncIterator

import pytest

from common.config import get_settings
from common.providers.base import FailureKind, ProviderAdapter, ProviderError
from common.schemas import ChatRequest, ResponseMessage
from gateway.providers import create_adapters
from tests.grader.client import tool

pytestmark = pytest.mark.live

FLASH = "gemini-3.1-flash-lite"
OSS = "openai/gpt-oss-20b"
GLM = "@cf/zai-org/glm-4.7-flash"
TOOLS = [tool("get_order_status")]
SCHEMA = {
    "type": "object",
    "properties": {"order_id": {"type": "string"}, "shipped": {"type": "boolean"}},
    "required": ["order_id", "shipped"],
}


@pytest.fixture
async def adapters() -> AsyncIterator[dict[str, ProviderAdapter]]:
    adapters = create_adapters(get_settings(), [])
    yield adapters
    for adapter in adapters.values():
        await adapter.aclose()


async def ask(adapter: ProviderAdapter, model: str, messages: list, **fields) -> ResponseMessage:
    request = ChatRequest(model=model, messages=messages, max_tokens=500, **fields)
    for wait_s in (5, 15, 0):
        try:
            return (await adapter.complete(request)).choices[0].message
        except ProviderError as error:
            # Gemini's free tier often answers 503, which says nothing about our request.
            if error.kind is not FailureKind.RETRYABLE or not wait_s:
                raise
            await asyncio.sleep(wait_s)


def question(orders: str) -> list[dict]:
    return [{"role": "user", "content": f"Use the tool: what is the status of {orders}?"}]


def with_results(messages: list, answer: ResponseMessage) -> list[dict]:
    """The conversation after every tool call was answered with "shipped"."""
    results = [
        {"role": "tool", "tool_call_id": call.id, "content": '{"status": "shipped"}'}
        for call in answer.tool_calls
    ]
    return [*messages, answer.model_dump(), *results]


@pytest.mark.parametrize(("name", "model"), [("gemini", FLASH), ("cloudflare", GLM)])
async def test_the_others_go_on_with_a_tool_call_that_groq_made(adapters, name, model):
    """Fallback in the middle of an agent run: the call has no signature of Google's."""
    messages = question("order TMT-104233")
    answer = await ask(adapters["groq"], OSS, messages, tools=TOOLS)
    final = await ask(adapters[name], model, with_results(messages, answer), tools=TOOLS)
    assert "shipped" in final.content.lower()


async def test_gemini_accepts_its_own_two_calls_back(adapters):
    """It signs only the first of them, so the second one goes back with the placeholder."""
    messages = question("the orders TMT-1 and TMT-2? Look up both at once")
    answer = await ask(adapters["gemini"], FLASH, messages, tools=TOOLS)
    assert len(answer.tool_calls) == 2
    final = await ask(adapters["gemini"], FLASH, with_results(messages, answer), tools=TOOLS)
    assert "shipped" in final.content.lower()


async def test_groq_gives_json_at_the_end_of_a_tool_conversation(adapters):
    """Groq does not take tools and a schema together, so the adapter asks for it in words."""
    messages = question("order TMT-104233")
    json_schema = {"name": "order", "schema": SCHEMA}
    fields = {"response_format": {"type": "json_schema", "json_schema": json_schema}}
    answer = await ask(adapters["groq"], OSS, messages, tools=TOOLS, **fields)
    assert answer.tool_calls, answer
    final = await ask(adapters["groq"], OSS, with_results(messages, answer), tools=TOOLS, **fields)
    assert json.loads(final.content) == {"order_id": "TMT-104233", "shipped": True}


def red_square() -> str:
    """A PNG of 64 x 64 red pixels as a data URL."""

    def part(name: bytes, data: bytes) -> bytes:
        checksum = zlib.crc32(name + data)
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", checksum)

    size = struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)
    pixels = zlib.compress((b"\0" + b"\xff\0\0" * 64) * 64)
    png = b"\x89PNG\r\n\x1a\n" + part(b"IHDR", size) + part(b"IDAT", pixels) + part(b"IEND", b"")
    return f"data:image/png;base64,{base64.b64encode(png).decode()}"


async def test_gemini_sees_a_picture(adapters):
    parts = [
        {"type": "text", "text": "Which colour is this square? One word."},
        {"type": "image_url", "image_url": {"url": red_square()}},
    ]
    answer = await ask(adapters["gemini"], FLASH, [{"role": "user", "content": parts}])
    assert "red" in answer.content.lower()
