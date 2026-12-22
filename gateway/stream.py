"""One answer on its way from a provider to the caller.

Providers are always asked to stream, also when the caller wants the answer in one piece. That way
the first-byte limit works for both, and there is only one format to read.
"""

import asyncio
import math
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator
from contextlib import aclosing
from typing import TYPE_CHECKING

import anyio
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from common.errors import GatewayError
from common.pricing import ModelInfo
from common.providers.base import FailureKind, ProviderError
from common.schemas import (
    SSE_DONE,
    ChatChunk,
    ChatRequest,
    ChatResponse,
    Choice,
    ChunkChoice,
    Delta,
    FunctionCall,
    ResponseMessage,
    ToolCall,
    ToolCallDelta,
    Usage,
    new_completion_id,
)
from common.trace import Attempt, TraceEvent

if TYPE_CHECKING:  # guard.py needs this file
    from gateway.guard import ChunkRestorer

# For the whole request, not per attempt, so no caller ever waits longer than this.
TOTAL_TIMEOUT_S = 60

# What a provider counts for one picture depends on its size in pixels, not in bytes.
IMAGE_TOKENS = 1000
IMAGE_DATA = re.compile(r"data:image/[\w.+-]+;base64,[\w+/=]+")


def estimate_tokens(text: str) -> int:
    """About four bytes of UTF-8 per token. Close for English, only a rough guess for Hindi."""
    return (len(text.encode()) + 3) // 4


def prompt_tokens(req: ChatRequest) -> int:
    """Our estimate of what the provider will count as input."""
    fields = {"messages", "tools", "response_format"}
    text = req.model_dump_json(include=fields, exclude_none=True)
    text, images = IMAGE_DATA.subn("", text)
    return estimate_tokens(text) + images * IMAGE_TOKENS


class AnswerBuilder:
    """Puts the chunks of an answer back together."""

    def __init__(self) -> None:
        self.id = new_completion_id()
        self.created = int(time.time())
        self.model = ""
        self.usage: Usage | None = None  # what the provider counted, if it told us
        self._choices: dict[int, Choice] = {}

    def add(self, chunk: ChatChunk) -> None:
        self.id, self.created, self.model = chunk.id, chunk.created, chunk.model
        self.usage = chunk.usage or self.usage
        for part in chunk.choices:
            choice = self._choices.setdefault(
                part.index, Choice(index=part.index, message=ResponseMessage(content=""))
            )
            choice.finish_reason = part.finish_reason or choice.finish_reason
            message = choice.message
            message.content += part.delta.content or ""
            for delta in part.delta.tool_calls or []:
                arguments = delta.function.arguments or ""
                if delta.id:  # only the first piece of a call has one
                    function = FunctionCall(name=delta.function.name, arguments=arguments)
                    call = ToolCall(id=delta.id, function=function, **(delta.model_extra or {}))
                    message.tool_calls = [*(message.tool_calls or []), call]
                else:
                    message.tool_calls[delta.index].function.arguments += arguments

    @property
    def text(self) -> str:
        """Everything the model wrote, tool calls included."""
        messages = [choice.message for choice in self._choices.values()]
        calls = [call.function for message in messages for call in message.tool_calls or []]
        return "".join(
            [message.content for message in messages]
            + [call.name + call.arguments for call in calls]
        )

    def response(self) -> ChatResponse:
        choices = [self._choices[index].model_copy(deep=True) for index in sorted(self._choices)]
        for choice in choices:
            if choice.message.tool_calls and not choice.message.content:
                choice.message.content = None  # as OpenAI does for a pure tool call
        return ChatResponse(
            id=self.id, created=self.created, model=self.model, choices=choices, usage=self.usage
        )


class ProviderAnswer:
    """One call to one provider: its time limits, its line in the trace and its connection.

    `attempt.latency_ms` runs from the first request for a chunk to the arrival of the last one. The
    gateway's overhead is the total time minus the latency of all attempts: what the caller waits
    longer than for the provider alone. Work on a chunk while the next one is still on its way
    delays nobody, so it does not count.
    """

    def __init__(
        self,
        chunks: AsyncGenerator[ChatChunk, None],
        model: ModelInfo,
        req: ChatRequest,
        deadline: float,
        patient: bool = False,
    ) -> None:
        self.model = model
        # Replaced as soon as we know better. Only a caller that hangs up leaves it as it is.
        self.attempt = Attempt(model.provider, model.id, outcome="cancelled", latency_ms=0.0)
        self.whole = AnswerBuilder()  # everything received so far
        self.usage_estimated = False
        self.empty = False  # it ended without any text or tool call
        self.error: ProviderError | None = None  # why it ended too early, if it did
        self.provider_failed = False  # that error is a reason not to ask this provider again soon
        self.first_text_ms: float | None = None
        self._chunks = chunks
        self._req = req
        self._deadline = deadline  # on the clock of the event loop, which anyio uses too
        # A slow answer is better than none, so when nobody else is left only the deadline counts.
        self._patience_s = math.inf if patient else model.first_byte_timeout_s
        self._clock = asyncio.get_running_loop().time
        self._started: float | None = None
        self._held: list[ChatChunk] = []  # received by begin(), not yet passed on

    async def begin(self) -> None:
        """Wait for the first text or tool call. Until then another model can still take over.

        An answer without either is a failure too, although its status is 200: a model that reasons
        can use up a small max_tokens before it writes a word.
        """
        started = self._clock()
        while chunk := await self._next(started):
            self._held.append(chunk)
            if any(choice.delta.content or choice.delta.tool_calls for choice in chunk.choices):
                self.attempt.outcome = "ok"
                self.first_text_ms = self.attempt.latency_ms
                return
        self.empty = True
        self.usage()  # these tokens were spent as well, so the trace shows them
        # Not RETRYABLE: the same model would do it again, and it is no reason to open a breaker.
        kind, status = FailureKind.UNAVAILABLE, 200
        self.attempt.outcome, self.attempt.status = kind.value, status
        self.error = ProviderError(kind, self.model.provider, "the answer was empty", status)
        raise self.error

    async def __aiter__(self) -> AsyncIterator[ChatChunk]:
        for chunk in self._held:
            if chunk.choices:  # the usage chunk is ours to send, and only when asked for
                yield chunk
        # A provider that falls silent half-way is given up as fast as one that never starts.
        while chunk := await self._next(self._clock()):
            if chunk.choices:
                yield chunk

    async def read_to_end(self) -> None:
        async for _ in self:
            pass

    async def _next(self, waiting_since: float) -> ChatChunk | None:
        self._started = self._started or time.perf_counter()
        limit = min(waiting_since + self._patience_s, self._deadline)
        try:
            # Not asyncio.timeout(): see unless_disconnected() in main.py. And not the shorter
            # anyio.fail_after(), which made every chunk 20% dearer.
            with anyio.CancelScope(deadline=limit) as scope:
                chunk = await anext(self._chunks)
            if scope.cancelled_caught:
                raise ProviderError(FailureKind.TIMEOUT, self.model.provider, "took too long")
        except StopAsyncIteration:
            return None
        except ProviderError as exc:
            self.attempt.outcome, self.attempt.status = exc.kind.value, exc.status
            self.error, self.provider_failed = exc, exc.counts_for_breaker
            if scope.cancelled_caught and limit == self._deadline:
                # The whole request took too long. Not its fault if it was still writing.
                silent_s = self._clock() - waiting_since
                self.provider_failed = silent_s >= self.model.first_byte_timeout_s
            raise
        finally:
            self.attempt.latency_ms = (time.perf_counter() - self._started) * 1000
        chunk.model = self.model.id  # our name for the model, so the caller sees who answered
        self.whole.add(chunk)
        return chunk

    def usage(self) -> Usage:
        """The provider's own count, or an estimate of what arrived when it sent none."""
        if self.whole.usage is None:
            sent, received = prompt_tokens(self._req), estimate_tokens(self.whole.text)
            self.usage_estimated = True
            self.whole.usage = Usage(
                prompt_tokens=sent, completion_tokens=received, total_tokens=sent + received
            )
        usage = self.whole.usage
        self.attempt.tokens_in = usage.prompt_tokens
        self.attempt.tokens_out = usage.completion_tokens
        return usage

    def response(self) -> ChatResponse:
        self.usage()
        return self.whole.response()

    async def aclose(self) -> None:
        """Hang up on the provider. Does nothing when the answer is already complete."""
        await self._chunks.aclose()


async def relay(
    answer: ProviderAnswer,
    req: ChatRequest,
    trace: TraceEvent,
    restorer: "ChunkRestorer | None" = None,
) -> AsyncIterator[str]:
    """The answer as server-sent events. The 200 is out, so a failure can only be an event too.

    `restorer` puts personal data back in. Without any in the request there is none, because even
    a little work for every chunk adds up.
    """
    try:
        async with aclosing(aiter(answer)) as chunks:
            async for chunk in chunks:
                if restorer is None:
                    yield chunk.sse()
                else:
                    for restored in restorer.feed(chunk):
                        yield restored.sse()
    except ProviderError as exc:
        error = GatewayError(
            "provider_unavailable", f"The answer broke off. {exc.provider}: {exc.message}"
        )
        trace.error_code = error.code
        yield error.sse()
        return
    for event in last_events(answer.whole, answer.usage, req, trace):
        yield event


async def replay(response: ChatResponse, req: ChatRequest, trace: TraceEvent) -> AsyncIterator[str]:
    """An answer that is already complete, sent as the stream that the caller asked for."""
    for choice in response.choices:
        message = choice.message
        calls = [
            ToolCallDelta(index=number, **call.model_dump())
            for number, call in enumerate(message.tool_calls or [])
        ]
        delta = Delta(role="assistant", content=message.content, tool_calls=calls or None)
        for part in (
            ChunkChoice(index=choice.index, delta=delta),
            ChunkChoice(index=choice.index, finish_reason=choice.finish_reason),
        ):
            yield ChatChunk(
                id=response.id, created=response.created, model=response.model, choices=[part]
            ).sse()
    for event in last_events(response, lambda: response.usage, req, trace):
        yield event


def last_events(
    whole: AnswerBuilder | ChatResponse,
    usage: Callable[[], Usage | None],
    req: ChatRequest,
    trace: TraceEvent,
) -> Iterator[str]:
    """How every good stream ends."""
    if req.wants_stream_usage:
        yield ChatChunk(id=whole.id, created=whole.created, model=whole.model, usage=usage()).sse()
    # Before the last event, because many clients hang up as soon as they have read it.
    trace.status, trace.error_code = "ok", None
    yield SSE_DONE


class EventStream(StreamingResponse):
    """Runs `finish` after the last byte, and also when the caller hangs up at any point.

    A `finally` inside the generator is not enough: a generator that never started, because the
    caller left while the headers went out, never runs its `finally`.
    """

    def __init__(
        self,
        events: AsyncIterator[str],
        headers: dict[str, str],
        finish: Callable[[], Awaitable[None]],
    ) -> None:
        super().__init__(
            events, headers={**headers, "cache-control": "no-cache"}, media_type="text/event-stream"
        )
        self._finish = finish

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            # A caller who stays connected but stops reading would keep the provider's connection
            # for ever. The limits above only watch the provider.
            with anyio.move_on_after(TOTAL_TIMEOUT_S + 5):
                await super().__call__(scope, receive, send)
        finally:
            await self._finish()
