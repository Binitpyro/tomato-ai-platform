"""A caller of the platform, for tests/contract and tests/grader. It knows only the public API.

TOMATO_BASE_URL  the platform behind Caddy. Default: http://localhost
TOMATO_MOCK_URL  the mock providers. Default: http://127.0.0.1:9100
                 Set it to an empty string for a deployment with real providers. Tests that
                 use the `mock` fixture then fail, and all others still work.
"""

import json
import os
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import httpx
import openai
import pytest
from openai.types.chat import ChatCompletionChunk

BASE_URL = os.environ.get("TOMATO_BASE_URL", "http://localhost").rstrip("/")
MOCK_URL = os.environ.get("TOMATO_MOCK_URL", "http://127.0.0.1:9100").rstrip("/")

KINDS = ["plain", "stream", "tools", "streamed tools"]

# Written out, so that a provider that drops out of the catalog fails its tests. OpenRouter has an
# adapter but no model in the catalog. The public server has no NVIDIA key: use -k "not nvidia".
PROVIDERS = ["groq", "gemini", "nvidia"]


def tool(name: str) -> dict[str, Any]:
    parameters = {
        "type": "object",
        "properties": {"order_id": {"type": "string"}},
        "required": ["order_id"],
    }
    function = {"name": name, "description": "Look up one order.", "parameters": parameters}
    return {"type": "function", "function": function}


def new_question(tools: bool = False) -> str:
    """Never the same twice, so the cache cannot answer in place of a provider."""
    order = 100_000 + secrets.randbelow(900_000)
    # Speaks of a tool only when there is one. Real models call one that does not exist otherwise.
    return f"What is the status of order TMT-{order}?" + (" Use the tool." if tools else "")


def chat_body(content: str | None = None, **fields: Any) -> dict[str, Any]:
    messages = [{"role": "user", "content": content or new_question("tools" in fields)}]
    return {"model": "auto", "messages": messages, **fields}


def chaos(*providers: str) -> dict[str, str]:
    return {"X-Tomato-Chaos": f"fail-provider={','.join(providers)}"}


def error_of(response: httpx.Response) -> tuple[int, str | None]:
    """(status, code) of an answer, after checking that an error has OpenAI's shape."""
    if response.is_success:
        return response.status_code, None
    error = response.json()["error"]
    assert error["message"] and error["type"], error
    return response.status_code, error["code"]


def usage_in(text: str) -> dict[str, int]:
    """The last usage object in a raw answer, streamed or not."""
    return json.loads(re.findall(r'"usage":\s*(\{[^{}]*\})', text)[-1])


@dataclass
class Reply:
    """An answer put back together, whether it was streamed or not."""

    text: str
    calls: list[tuple[str, str]]  # (tool name, arguments)
    finish: str | None


def join(chunks: Iterable[ChatCompletionChunk]) -> Reply:
    text, finish = "", None
    calls: dict[int, tuple[str, str]] = {}
    for chunk in chunks:
        for choice in chunk.choices:
            text += choice.delta.content or ""
            finish = choice.finish_reason or finish
            for call in choice.delta.tool_calls or []:
                name, arguments = calls.get(call.index, ("", ""))
                name += call.function.name or ""
                calls[call.index] = (name, arguments + (call.function.arguments or ""))
    return Reply(text, list(calls.values()), finish)


class Team:
    """One team with one key."""

    def __init__(self, http: httpx.Client, api_key: str) -> None:
        self.http = http
        self.api_key = api_key
        # No SDK retries: they would hide a request that failed.
        self.sdk = openai.OpenAI(
            api_key=api_key, base_url=f"{BASE_URL}/v1", max_retries=0, timeout=90, http_client=http
        )

    def ask(
        self,
        kind: str = "plain",
        content: str | None = None,
        headers: dict[str, str] | None = None,
        **fields: Any,
    ) -> Reply:
        """Ask through the SDK in one of the KINDS, and check that the answer is complete."""
        create = self.sdk.chat.completions.create
        if "tools" in kind:
            fields["tools"] = [tool("get_order_status")]
        body = chat_body(content, **fields)
        if "stream" in kind:
            reply = join(create(**body, stream=True, extra_headers=headers))
        else:
            choice = create(**body, extra_headers=headers).choices[0]
            calls = [call.function for call in choice.message.tool_calls or []]
            reply = Reply(
                choice.message.content or "",
                [(call.name, call.arguments) for call in calls],
                choice.finish_reason,
            )
        if "tools" in kind:
            assert reply.finish == "tool_calls", reply
            assert [name for name, _ in reply.calls] == ["get_order_status"], reply
            assert "order_id" in json.loads(reply.calls[0][1]), reply
        else:
            assert reply.text and reply.finish in ("stop", "length"), reply
        return reply

    def problem(self, *args: Any, **kwargs: Any) -> str | None:
        """What went wrong with `ask`, or None: lets a test try everything, then report it all."""
        try:
            self.ask(*args, **kwargs)
        except (openai.OpenAIError, httpx.HTTPError, AssertionError) as error:
            return f"{type(error).__name__}: {error}"
        return None

    def post(
        self, content: str | None = None, headers: dict[str, str] | None = None, **fields: Any
    ) -> httpx.Response:
        """Ask without the SDK, to look at the status, the headers and the raw text."""
        return self.http.post(
            f"{BASE_URL}/v1/chat/completions",
            json=chat_body(content, **fields),
            headers={"Authorization": f"Bearer {self.api_key}", **(headers or {})},
        )


class Mock:
    """Steers the fake providers. CONTRACTS.md, "Mock providers", lists the fields."""

    def __init__(self, http: httpx.Client) -> None:
        self.http = http

    def set(self, provider: str, **behaviour: Any) -> None:
        self.http.put(f"{MOCK_URL}/_mock/{provider}", json=behaviour).raise_for_status()

    def reset(self) -> None:
        self.http.delete(f"{MOCK_URL}/_mock").raise_for_status()

    def requests(self) -> list[dict[str, Any]]:
        """What left the gateway since the last reset: [{"provider", "body"}], oldest first."""
        return self.http.get(f"{MOCK_URL}/_mock/requests").raise_for_status().json()

    def called(self) -> list[str]:
        return [request["provider"] for request in self.requests()]

    def reported_usage(self, request: dict[str, Any]) -> dict[str, int]:
        """The usage a provider gave for a recorded request. The mock always answers alike, so
        asking it again shows what the gateway was told."""
        url = f"{MOCK_URL}/{request['provider']}/v1/chat/completions"
        return usage_in(self.http.post(url, json=request["body"]).raise_for_status().text)


class Gateway:
    def __init__(self, http: httpx.Client) -> None:
        self.http = http
        self.mock = Mock(http)

    def new_team(self, **limits: Any) -> Team:
        response = self.http.post(f"{BASE_URL}/api/eval/team", json=limits)
        if not response.is_success:
            # Not an assertion, so that a test marked "expected to fail" cannot hide it.
            pytest.fail(f"POST /api/eval/team: {response.status_code} {response.text}")
        return Team(self.http, response.json()["api_key"])

    def providers(self) -> list[str]:
        response = self.http.get(f"{BASE_URL}/api/eval/providers")
        if not response.is_success:
            pytest.fail(f"GET /api/eval/providers: {response.status_code} {response.text}")
        return response.json()["providers"]

    def only(self, provider: str) -> dict[str, str]:
        """The header that leaves one provider, by failing all the others."""
        return chaos(*(name for name in self.providers() if name != provider))
