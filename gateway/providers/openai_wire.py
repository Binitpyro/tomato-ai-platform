"""The adapter behind all providers, which all speak OpenAI's wire format.

What each provider does differently was measured with scripts/probe_providers.py; CONTRACTS.md has
the table. Differences in what we receive are handled here for everyone, because the fixes do no
harm where they are not needed. Differences in what we may send are in the files named after them.
"""

import json
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import anyio
import httpx
from httpx_aiohttp import AiohttpTransport

from common.providers.base import FailureKind, ProviderError, classify_status, new_tool_call_id
from common.schemas import (
    ChatChunk,
    ChatRequest,
    ChatResponse,
    ChunkChoice,
    Delta,
    FinishReason,
    FunctionDelta,
    ToolCallDelta,
    Usage,
    new_completion_id,
)
from gateway.stream import AnswerBuilder

CONNECT_TIMEOUT_S = 2
# Only a safety net: the router's own limits are shorter. Without it httpx gives up after 5 s.
READ_TIMEOUT_S = 60
DRAIN_TIMEOUT_S = 1
# Shared by all clients, because reading the certificates takes up to a second.
SSL_CONTEXT = httpx.create_ssl_context()

# Body fields that switch reasoning off or down. Reasoning delays the first token and costs output
# tokens. Sources and measurements: CANDIDATES in scripts/probe_providers.py.
REASONING_OFF: dict[str, dict[str, Any]] = {
    "qwen/qwen3.8-27b": {"reasoning_effort": "none"},
    "openai/gpt-oss-20b": {"reasoning_effort": "low"},  # cannot be switched off
    "openai/gpt-oss-120b": {"reasoning_effort": "low"},  # cannot be switched off
    "nvidia/nemotron-3.5-lightning-30b-a3b": {"chat_template_kwargs": {"enable_thinking": False}},
    "qwen/qwen4-35b-a3b": {"chat_template_kwargs": {"enable_thinking": False}},
    "thinkingmachines/inkling-2-mini": {"reasoning_effort": "none"},  # measured: reasons anyway
    "nvidia/nemotron-3.5-lightning:free": {"reasoning": {"enabled": False}},
    "@cf/zai-org/glm-4.7-flash": {"chat_template_kwargs": {"enable_thinking": False}},
    "gemma4:e4b": {"reasoning_effort": "none"},  # measured with Ollama, not by the probe
}

# `prompt` is our own field, and `user` may identify a customer. The rest is set in `body`.
NOT_SENT = {"prompt", "user", "stream", "stream_options", "max_tokens", "max_completion_tokens"}

# Callers often send a streamed tool call back with extra fields such as `index`. extra_content is
# Gemini's, and the other providers were measured to accept it.
TOOL_CALL_FIELDS = {"id", "type", "function", "extra_content"}

# An error's code or type, such as "invalid_request_error". Letters and underscores only, so
# neither a key nor a sentence from the prompt can match.
ERROR_NAME = re.compile(r'"(code|status|type)":\s*"([A-Za-z_]{1,40})"')


class OpenAIAdapter:
    # Request fields this provider does not support. They only fine-tune an answer, so leaving
    # them out is better than failing.
    unsupported: frozenset[str] = frozenset()
    # Text that shows a 4xx is the fault of the provider or its model, not of the caller.
    provider_faults: tuple[str, ...] = ()
    # Agents send their tools and a JSON format on every step. True when that does not work here:
    # the format is then asked for in words.
    tools_or_format = False

    def __init__(self, name: str, base_url: str, api_key: str, models: Sequence[str]) -> None:
        self.name = name
        self.models = models
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            # No limit for reading: ProviderAnswer has one for every chunk, and a second timer for
            # each of them costs processor time.
            timeout=httpx.Timeout(READ_TIMEOUT_S, connect=CONNECT_TIMEOUT_S, read=None),
            # aiohttp reads the network with C code, and hands over at once all that has arrived.
            transport=AiohttpTransport(
                verify=SSL_CONTEXT,
                # Idle connections are kept for a while, because a new one costs a TLS handshake.
                limits=httpx.Limits(max_connections=200, keepalive_expiry=60),
            ),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def body(self, req: ChatRequest) -> dict[str, Any]:
        """The request as this provider wants it."""
        body = req.model_dump(exclude_none=True, exclude=NOT_SENT | self.unsupported)
        for message in body["messages"]:
            message.setdefault("content", None)  # null was measured to work, a missing field not
            if message["role"] == "developer":
                message["role"] = "system"  # the older name, which every provider knows
            if "tool_calls" in message:
                message["tool_calls"] = [
                    {name: value for name, value in call.items() if name in TOOL_CALL_FIELDS}
                    for call in message["tool_calls"]
                ]
        if not req.tools:
            for name in ("tools", "tool_choice", "parallel_tool_calls"):
                body.pop(name, None)
        wanted = req.response_format
        if self.tools_or_format and req.tools and wanted and wanted.type != "text":
            del body["response_format"]
            schema = json.dumps((wanted.json_schema or {}).get("schema", {"type": "object"}))
            rule = (
                "Your final answer must be only a JSON document, without a code block around it,"
                f" that fits this schema: {schema}"
            )
            body["messages"].insert(0, {"role": "system", "content": rule})
        if req.output_limit:
            body["max_tokens"] = req.output_limit
        body |= {"stream": True, "stream_options": {"include_usage": True}}
        return body | REASONING_OFF.get(req.model, {})

    async def complete(self, req: ChatRequest) -> ChatResponse:
        answer = AnswerBuilder()
        async for chunk in self.stream(req):
            answer.add(chunk)
        return answer.response()

    async def stream(self, req: ChatRequest) -> AsyncGenerator[ChatChunk, None]:
        """Yield the answer, then one chunk without choices that holds the usage, if there is any.

        Leaving this generator, also by cancelling it, closes the upstream connection.
        """
        reader = ChunkReader(self.name, req.model, one_call=req.parallel_tool_calls is False)
        body = self.body(req)
        try:
            async with self._client.stream("POST", "chat/completions", json=body) as response:
                if not response.is_success:
                    await response.aread()
                    raise self._failure(response.status_code, response.text, response.headers)
                async for documents in payloads(response):
                    for chunk in self._read_all(reader, documents):
                        yield chunk
        except httpx.TimeoutException:
            raise ProviderError(FailureKind.TIMEOUT, self.name, "took too long") from None
        except (httpx.HTTPError, aiohttp.ClientError) as exc:
            # Only the type: the text of such an error can hold the URL.
            problem = f"the connection failed ({type(exc).__name__})"
            raise ProviderError(FailureKind.RETRYABLE, self.name, problem) from None
        if not reader.finished:
            raise ProviderError(FailureKind.RETRYABLE, self.name, "the answer was cut off")
        if reader.usage:
            yield reader.chunk([], usage=reader.usage)

    def _read_all(self, reader: "ChunkReader", documents: list[bytes]) -> Iterator[ChatChunk]:
        """What arrives together leaves together: neighbouring pieces of text become one chunk.

        When there is much to do, more pieces arrive before we look again. All that comes after this
        is then done once for all of them, so the gateway gets cheaper just when it has to.
        """
        waiting: ChatChunk | None = None
        try:
            for data in documents:
                chunk = self._read(reader, data)
                if not chunk:
                    continue
                if waiting and is_text(waiting) and is_text(chunk):
                    if waiting.choices[0].index == chunk.choices[0].index:
                        waiting.choices[0].delta.content += chunk.choices[0].delta.content
                        continue
                if waiting:
                    yield waiting
                waiting = chunk
        except ProviderError:
            if waiting:  # it arrived before the error, so the caller gets it
                yield waiting
            raise
        if waiting:
            yield waiting

    def _read(self, reader: "ChunkReader", data: bytes) -> ChatChunk | None:
        try:
            payload = json.loads(data)
            error = payload.get("error")
            if not error:
                return reader.read(payload)
        except (ValueError, TypeError, AttributeError, KeyError):
            problem = "sent something that is not a chat completion"
            raise ProviderError(FailureKind.RETRYABLE, self.name, problem) from None
        # The 200 was already out when this failed, so the real status is inside the chunk.
        details = error if isinstance(error, dict) else {}
        codes = [details.get("status_code"), details.get("code")]
        status = next((code for code in codes if isinstance(code, int) and code >= 400), 500)
        raise self._failure(status, data.decode(errors="replace"), {})

    def _failure(self, status: int, text: str, headers: Mapping[str, str]) -> ProviderError:
        """Describe a refusal in our own words: the provider's may quote a key or the prompt."""
        kind = classify_status(status)
        evidence = f"HTTP {status} {text}"
        if kind is FailureKind.CLIENT_ERROR and any(s in evidence for s in self.provider_faults):
            kind = FailureKind.UNAVAILABLE
        names = dict(ERROR_NAME.findall(text))
        name = names.get("code") or names.get("status") or names.get("type")  # the most exact one
        message = f"HTTP {status} ({name})" if name else f"HTTP {status}"
        return ProviderError(kind, self.name, message, status, retry_after(headers, text))


def is_text(chunk: ChatChunk) -> bool:
    """Whether it is a piece of text and nothing else, as nearly every chunk is."""
    if len(chunk.choices) != 1:
        return False
    [choice] = chunk.choices
    delta = choice.delta
    return bool(delta.content and not (delta.role or delta.tool_calls or choice.finish_reason))


async def payloads(response: httpx.Response) -> AsyncIterator[list[bytes]]:
    """The JSON documents in a reply, those that arrived together in one list: one per `data:` line,
    or the whole body when it is not a stream."""
    if "text/event-stream" not in response.headers.get("content-type", ""):
        yield [await response.aread()]
        return
    # Not response.aiter_lines(): it also splits at U+2028, which may appear inside JSON text.
    blocks = response.aiter_bytes()
    rest = b""
    async for block in blocks:
        *lines, rest = (rest + block).split(b"\n")
        documents = []
        for line in lines:
            # Everything else is blank, an `event:` line or a ": keep-alive" comment.
            if line.startswith(b"data:"):
                data = line[5:].strip()
                if data == b"[DONE]":
                    if documents:
                        yield documents
                    # The end of the body follows, mostly in the same packet. Only a connection
                    # that was read to its end is used again, which saves the next TLS handshake.
                    # The answer is complete, so an error here is no reason to throw it away.
                    with suppress(httpx.HTTPError), anyio.move_on_after(DRAIN_TIMEOUT_S):
                        async for _ in blocks:
                            pass
                    return
                documents.append(data)
        if documents:
            yield documents


def clean(text: str) -> str:
    """Replace half of an emoji. JSON can hold one, but nothing can write it out again."""
    return text.encode(errors="replace").decode()


def retry_after(headers: Mapping[str, str], text: str) -> float | None:
    """Seconds to wait, from the header or, for Google, from the error body. None when not given."""
    in_body = re.search(r'"retryDelay":\s*"([\d.]+)s"', text)
    value = headers.get("retry-after") or (in_body[1] if in_body else "")
    try:
        return max(0.0, float(value))
    except ValueError:  # nothing given, or a date
        return None


@dataclass
class ChoiceState:
    """What must be remembered about one choice between two chunks."""

    started: bool = False
    finished: bool = False
    # The number we gave each tool call, by whatever the provider identifies the call with.
    calls: dict[Any, int] = field(default_factory=dict)
    current: Any = None


class ChunkReader:
    """Turns the chunks of one answer into ours, whatever the provider's habits are."""

    def __init__(self, provider: str, model: str, one_call: bool = False) -> None:
        self.provider, self.model = provider, model
        # The caller sent parallel_tool_calls: false. Gemini does not know that field, and a caller
        # that runs only the first of two calls would send back a broken conversation.
        self.one_call = one_call
        self.id, self.created = new_completion_id(), int(time.time())
        self.usage: Usage | None = None
        self.states: dict[int, ChoiceState] = {}

    @property
    def finished(self) -> bool:
        return bool(self.states) and all(state.finished for state in self.states.values())

    def chunk(self, choices: list[ChunkChoice], usage: Usage | None = None) -> ChatChunk:
        return ChatChunk(
            id=self.id, created=self.created, model=self.model, choices=choices, usage=usage
        )

    def read(self, payload: dict[str, Any]) -> ChatChunk | None:
        """None when the chunk holds nothing for the caller, such as reasoning or only a role."""
        if payload.get("usage"):
            self.usage = Usage.model_validate(payload["usage"])  # when repeated, the last counts
        choices = [self._choice(raw) for raw in payload.get("choices") or []]
        choices = [choice for choice in choices if choice]
        return self.chunk(choices) if choices else None

    def _choice(self, raw: dict[str, Any]) -> ChunkChoice | None:
        index = raw.get("index") or 0
        state = self.states.setdefault(index, ChoiceState())
        # An answer that came in one piece has a "message" of nearly the same shape as a delta.
        delta = raw.get("delta") or raw.get("message") or {}
        content = clean(delta.get("content") or "") or None
        calls = [self._tool_call(state, call) for call in delta.get("tool_calls") or []]
        if self.one_call:
            calls = [call for call in calls if call.index == 0]
        finish = None
        if raw.get("finish_reason") and not state.finished:  # OpenRouter sends it twice
            finish = self._finish_reason(raw["finish_reason"], called_a_tool=bool(state.calls))
            state.finished = True
        if not (content or calls or finish):
            return None
        role = None if state.started else "assistant"
        state.started = True
        return ChunkChoice(
            index=index,
            delta=Delta(role=role, content=content, tool_calls=calls or None),
            finish_reason=finish,
        )

    def _tool_call(self, state: ChoiceState, raw: dict[str, Any]) -> ToolCallDelta:
        function = raw.get("function") or {}
        name, arguments = function.get("name"), clean(function.get("arguments") or "")
        call = raw.get("index")
        if call is None:
            # Gemini does not number its calls: a new id starts one, or a name if there is no id.
            call = raw.get("id") or (f"call {len(state.calls)}" if name else state.current)
        state.current = call
        if call in state.calls:
            return ToolCallDelta(
                index=state.calls[call], function=FunctionDelta(arguments=arguments)
            )
        if not name:
            raise self._garbled()
        state.calls[call] = len(state.calls)
        # Gemini's thought signature travels in this field and must come back on the next turn.
        extra = {"extra_content": raw["extra_content"]} if raw.get("extra_content") else {}
        return ToolCallDelta(
            index=state.calls[call],
            id=new_tool_call_id(),
            type="function",
            function=FunctionDelta(name=name, arguments=arguments),
            **extra,
        )

    def _finish_reason(self, raw: str, called_a_tool: bool) -> FinishReason:
        reason = raw.lower()
        if "malformed" in reason:
            raise self._garbled()
        if reason == "error":
            raise ProviderError(FailureKind.RETRYABLE, self.provider, "the answer broke off")
        if reason in ("length", "max_tokens"):
            return "length"
        if any(word in reason for word in ("filter", "safety", "recitation", "prohibited")):
            return "content_filter"
        # Decided by what arrived, because Gemini says "stop" even when it calls a tool.
        return "tool_calls" if called_a_tool else "stop"

    def _garbled(self) -> ProviderError:
        problem = "the model garbled a tool call"
        return ProviderError(FailureKind.UNAVAILABLE, self.provider, problem)
